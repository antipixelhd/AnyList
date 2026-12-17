"""Select eligible shared activity, then enrich the selected page."""

from datetime import date, datetime
from types import SimpleNamespace

from sqlalchemy import Boolean, Integer, column, select, text
from sqlalchemy.dialects.postgresql import JSONB

from core import list_categories, tracking_projection
from core.activity_ratings import AIRED, attach_series_ratings, series_rating_breakdown
from core.catalogue_normalize import image
from core.game_activity import PUBLIC_FLAGS
from core.media_images import IMAGE_POLICY_VERSION
from dependencies import invalid_session
from models import User, UserProfileData
from models.tracking import TrackingActivity


_ANIME = """
    jsonb_path_exists(m.tmdb_data, '$.genres[*] ? (@ like_regex "^animation$" flag "i"
        || @.name like_regex "^animation$" flag "i")')
    AND (m.tmdb_data ->> 'original_language' = 'ja'
        OR jsonb_path_exists(m.tmdb_data, '$.origin_country[*] ? (@ like_regex "^jp$" flag "i")')
        OR jsonb_path_exists(m.tmdb_data, '$.production_countries[*].iso_3166_1 ? (@ like_regex "^jp$" flag "i")'))
"""
_GAME_EVENT = ' OR '.join(f"c.payload -> '{flag}' = 'true'::jsonb" for flag in PUBLIC_FLAGS)
_SCREEN_ELIGIBLE = f"""
    ctx.screen AND EXISTS (
        SELECT FROM media m WHERE m.id = c.subject_id AND m.media_type::text = c.kind
            AND (ctx.show_anime OR NOT coalesce(({_ANIME}), false))
    )
"""
_GAME_ELIGIBLE = f"""
    ctx.games AND EXISTS (
        SELECT FROM catalogue_entities g WHERE g.id = c.subject_id AND g.kind = 'game'
    ) AND ({_GAME_EVENT})
      AND (EXISTS (SELECT FROM game_entries e WHERE e.user_id = c.author_id AND e.work_id = c.subject_id)
        OR EXISTS (SELECT FROM game_child_states e WHERE e.user_id = c.author_id AND e.work_id = c.subject_id
                   AND e.base_entry_id IS NOT NULL))
"""
_ELIGIBLE = f"((c.kind <> 'game' AND {_SCREEN_ELIGIBLE}) OR (c.kind = 'game' AND {_GAME_ELIGIBLE}))"
_FOLLOWED = """SELECT f.following_id AS author_id FROM follows f
    JOIN user_profiles p ON p.user_id = f.following_id AND p.privacy_level = 'public'
    WHERE f.follower_id = :viewer"""
_SESSION = """
    SELECT CAST(:screen AS boolean) AS screen, (:games AND (u.is_admin OR u.games_access)) AS games,
           coalesce(s.show_anime, false) AS show_anime
    FROM users u LEFT JOIN global_settings s ON s.id = 1
    WHERE u.id = :viewer AND u.session_version = :version
"""
_AUTHORIZED = """
    SELECT CAST(:screen AS boolean) AS screen, CAST(:games AS boolean) AS games, coalesce(
        (SELECT show_anime FROM global_settings WHERE id = 1), false) AS show_anime
"""
_CARD_FIELDS = """
    c.card_id, c.sort_at, c.author_id, c.kind, c.subject_id, c.status, c.score, c.payload,
    u.username, p.display_name, p.avatar_path IS NOT NULL AS has_avatar,
    m.title, m.poster_path, m.tmdb_data -> '_anylist_images' AS screen_images,
    m.tmdb_data -> 'seasons' AS seasons, g.name, g.image_url, g.attributes ->> 'game_class' AS game_class,
    e.completion_seconds
"""
_CARD_JOINS = """
    LEFT JOIN users u ON u.id = c.author_id
    LEFT JOIN user_profiles p ON p.user_id = c.author_id
    LEFT JOIN media m ON c.kind <> 'game' AND m.id = c.subject_id
    LEFT JOIN catalogue_entities g ON c.kind = 'game' AND g.id = c.subject_id
    LEFT JOIN game_entries e ON e.work_id = g.id AND e.user_id = c.author_id
"""
_CATEGORY_JOIN = "LEFT JOIN user_settings s ON c.kind = 'game' AND s.user_id = c.author_id"
_HOME_FIELDS = (
    'status_changed', 'started_watching', 'continued_watching', 'season_status', 'season_number', 'season_names',
    'series_completed', 'season_ratings', 'season_rating_group', 'rating_snapshot', 'rating_changed', 'rating_first',
    'previous_score', 'finished_seasons', 'season_completion_id', 'completion_date_source', 'episode_order',
    'episodes_watched', 'position_start', 'position', 'progress', 'bulk_progress', 'hours_changed',
    'achievements_changed', 'added_to_list', 'completion_seconds',
)


def home_cards(cards):
    results = []
    for card in cards:
        media = card['media']
        fields = ('id', 'type', 'title', 'poster', 'game_class')
        result = {
            **{key: card[key] for key in ('key', 'created_at', 'user_id', 'username', 'display_name', 'has_avatar',
                                          'status', 'score')},
            'media': {key: media[key] for key in fields if key in media},
            'payload': {key: card['payload'][key] for key in _HOME_FIELDS if key in card['payload']},
        }
        if rating := card.get('rating_breakdown'):
            result['rating_breakdown'] = {
                key: rating[key] for key in ('series_score', 'season_scores') if key in rating
            }
        results.append(result)
    return results


def _feed_query(*, session, following, title, cursor, home):
    authors = _FOLLOWED if following else """
        SELECT u.id AS author_id FROM users u LEFT JOIN user_profiles p ON p.user_id = u.id
        WHERE u.id = :owner AND (u.id = :viewer OR (p.privacy_level = 'public' AND (
            :viewer <> -1 OR EXISTS (SELECT FROM global_settings WHERE id = 1 AND enable_logged_out_navigation))))
    """
    context = _SESSION if session else _AUTHORIZED
    title_match = 'AND c.kind = :kind AND c.subject_id = :subject' if title else ''
    job_match = """AND j.subject_id = :subject
        AND j.domain = CASE WHEN :kind = 'game' THEN 'game' ELSE 'screen' END""" if title else ''
    older = 'AND (c.sort_at, c.card_id) < (:sort_at, :card_id)' if cursor else ''
    suppressed = """
        suppressed AS MATERIALIZED (
            SELECT j.author_id, j.subject_id, j.source_group, j.domain
            FROM activity_card_jobs j JOIN authors a USING (author_id)
            WHERE least(j.hide_stale_on, j.due_on) <= :today
        ),
    """ if home else ''
    pending = """
        AND NOT EXISTS (
            SELECT FROM suppressed j
            WHERE j.author_id = c.author_id AND j.subject_id = c.subject_id AND j.source_group = c.source_group
              AND j.domain = CASE WHEN c.kind = 'game' THEN 'game' ELSE 'screen' END
        )
    """ if home else ''
    common = f"{title_match} {older} AND {_ELIGIBLE} {pending}"
    require_current = '' if home else f"""
        AND NOT EXISTS (
            SELECT FROM activity_card_jobs j JOIN authors a USING (author_id)
            WHERE (j.due_on IS NULL OR j.due_on <= :today)
              AND CASE WHEN j.domain = 'game' THEN ctx.games ELSE ctx.screen END {job_match}
        )
    """
    if following and not title and not cursor:
        # Try bounded per-author index scans. The full history is considered
        # only when eligibility has left the recent result underfilled.
        def candidates(recent):
            floor = 'AND c.sort_at >= (SELECT start_at FROM floor)' if recent else ''
            return f"""
                SELECT c.card_id, c.sort_at FROM authors a
                CROSS JOIN readiness ctx
                CROSS JOIN LATERAL (
                    SELECT c.card_id, c.sort_at FROM activity_cards c
                    WHERE c.author_id = a.author_id AND ctx.ready {floor} {common}
                    ORDER BY c.sort_at DESC, c.card_id DESC LIMIT :limit
                ) c ORDER BY c.sort_at DESC, c.card_id DESC LIMIT :limit
            """
        selection = f"""
            floor AS (SELECT max(sort_at) - INTERVAL '1 day' *
                (96.0 / greatest((SELECT count(*) FROM authors), 1)) AS start_at FROM activity_cards),
            recent AS MATERIALIZED ({candidates(True)}),
            selected AS (
                SELECT * FROM recent WHERE (SELECT count(*) FROM recent) = :limit
                UNION ALL
                SELECT c.* FROM ({candidates(False)}) c WHERE (SELECT count(*) FROM recent) < :limit
            )
        """
    else:
        selection = f"""
            selected AS (
                SELECT c.card_id, c.sort_at FROM activity_cards c CROSS JOIN readiness ctx
                WHERE ctx.ready AND EXISTS (SELECT FROM authors a WHERE a.author_id = c.author_id) {common}
                ORDER BY c.sort_at DESC, c.card_id DESC LIMIT :limit
            )
        """
    return text(f"""
        WITH ctx AS MATERIALIZED ({context}), authors AS MATERIALIZED ({authors}),
        {suppressed}
        readiness AS MATERIALIZED (
            SELECT ctx.*, (
                (NOT ctx.screen OR EXISTS (SELECT FROM activity_card_backfill
                    WHERE domain = 'screen' AND scanned_id = stop_id))
                AND (NOT ctx.games OR EXISTS (SELECT FROM activity_card_backfill
                    WHERE domain = 'game' AND scanned_id = stop_id))
                {require_current}
            ) AS ready FROM ctx
        ),
        {selection}
        SELECT ctx.ready, ctx.screen, ctx.games, {_CARD_FIELDS}{'' if home else ', s.preferences'}
        FROM readiness ctx LEFT JOIN selected picked ON true
        LEFT JOIN activity_cards c ON c.card_id = picked.card_id
        {_CARD_JOINS}
        {'' if home else _CATEGORY_JOIN}
        ORDER BY picked.sort_at DESC, picked.card_id DESC
    """)


def present(row, *, home=False):
    created_at = datetime.fromisoformat(row.sort_at) if isinstance(row.sort_at, str) else row.sort_at
    card = dict(key=row.card_id, created_at=created_at, user_id=row.author_id,
                username=row.username, display_name=row.display_name or row.username, has_avatar=row.has_avatar,
                status=row.status, score=row.score, payload=dict(row.payload))
    if row.kind == 'game':
        card['media'] = dict(id=row.subject_id, type='game', title=row.name,
                             poster=image(row.image_url), game_class=row.game_class)
        card['payload']['completion_seconds'] = row.completion_seconds
        if not home:
            categories = list_categories.resolve(preferences=row.preferences).categories
            card['status_label'] = next((category.label for category in categories if category.id == row.status), None)
    else:
        images = row.screen_images or {}
        poster = images.get('primary_poster') if images.get('version') == IMAGE_POLICY_VERSION else None
        card['media'] = dict(id=row.subject_id, type=row.kind, title=row.title, poster=poster or row.poster_path)
        if row.kind == 'series':
            tracking_projection.present_season_artwork(card, SimpleNamespace(tmdb_data={'seasons': row.seasons or []}))
    return card


def profile_projection(*, viewer_id, screen, games, games_allowed,
                       owner_id_sql='users.id', screen_sql=None, games_sql=None, allowed_sql=None):
    """Include both bounded activity sections and series rating breakdowns in the authorized Overview read."""
    screen_cond = screen_sql if screen_sql is not None else f'(:shows_screen OR {owner_id_sql} <> :viewer)'
    games_cond = games_sql if games_sql is not None else f'(:can_play AND (:shows_games OR {owner_id_sql} <> :viewer))'
    gate_cond = f' AND ({allowed_sql})' if allowed_sql is not None else ''
    rating_card = """
        c.kind = 'series'
        AND coalesce(c.score, 0) > 0
        AND (c.payload -> 'rating_changed' = 'true'::jsonb OR c.payload -> 'rating_snapshot' = 'true'::jsonb)
    """
    statement = text(f"""
        WITH ctx AS (
            SELECT ({screen_cond}) AS screen,
                   ({games_cond}) AS games,
                   coalesce(global_settings.show_anime, false) AS show_anime
        ), ready AS (
            SELECT ctx.* FROM ctx WHERE {owner_id_sql} IS NOT NULL{gate_cond}
                AND (NOT ctx.screen OR EXISTS (SELECT FROM activity_card_backfill
                    WHERE domain = 'screen' AND scanned_id = stop_id))
                AND (NOT ctx.games OR EXISTS (SELECT FROM activity_card_backfill
                    WHERE domain = 'game' AND scanned_id = stop_id))
                AND NOT EXISTS (
                    SELECT FROM activity_card_jobs j
                    WHERE j.author_id = {owner_id_sql} AND (j.due_on IS NULL OR j.due_on <= :today)
                        AND CASE WHEN j.domain = 'game' THEN ctx.games ELSE ctx.screen END
                )
        ), picked AS (
            (SELECT c.card_id FROM activity_cards c CROSS JOIN ready ctx
             WHERE c.author_id = {owner_id_sql} AND c.kind <> 'game' AND {_SCREEN_ELIGIBLE}
             ORDER BY c.sort_at DESC, c.card_id DESC LIMIT 12)
            UNION ALL
            (SELECT c.card_id FROM activity_cards c CROSS JOIN ready ctx
             WHERE c.author_id = {owner_id_sql} AND c.kind = 'game' AND {_GAME_ELIGIBLE}
             ORDER BY c.sort_at DESC, c.card_id DESC LIMIT 12)
        )
        SELECT CASE WHEN EXISTS (SELECT FROM ready) THEN coalesce(
          (SELECT jsonb_agg(card ORDER BY card.sort_at DESC, card.card_id COLLATE "C" DESC) FROM (
            SELECT {_CARD_FIELDS}, s.preferences,
                   te.id IS NOT NULL AS has_tracked_entry,
                   te.rating_mode AS tracked_rating_mode,
                   te.manual_score AS tracked_manual_score,
                   te.season_scores AS tracked_season_scores,
                   CASE WHEN {rating_card} THEN (
                       SELECT jsonb_agg(jsonb_build_object(
                           'order', coalesce(r.episode_order, 'tmdb:aired'),
                           'season', r.season_number,
                           'rating', r.rating
                       ))
                       FROM ratings r
                       WHERE r.user_id = c.author_id
                         AND r.media_id = c.subject_id
                         AND (
                             (r.season_number > 0 AND coalesce(r.episode_order, 'tmdb:aired')
                                 = coalesce(nullif(c.payload ->> 'episode_order', ''), 'tmdb:aired'))
                             OR (te.id IS NULL AND r.season_number IS NULL AND r.episode_order IS NULL)
                         )
                   ) END AS series_ratings
            FROM picked JOIN activity_cards c USING (card_id)
            {_CARD_JOINS} {_CATEGORY_JOIN}
            LEFT JOIN tracked_entries te
              ON {rating_card} AND te.user_id = c.author_id AND te.media_id = c.subject_id
          ) card), '[]'::jsonb) END AS activity
    """)
    params = {'today': date.today()}
    if screen_sql is None or games_sql is None:
        params['viewer'] = viewer_id if viewer_id is not None else -1
    if screen_sql is None:
        params['shows_screen'] = screen
    if games_sql is None:
        params['shows_games'] = games
        params['can_play'] = games_allowed
    return statement.bindparams(**params).unique_params().columns(column('activity', JSONB)).scalar_subquery().label('shared_activity')


async def present_profile(db, payload):
    cards = []
    needs_query = False
    for row in payload:
        card = present(SimpleNamespace(**row))
        if 'has_tracked_entry' in row:
            details = card['payload']
            if (card['media']['type'] == 'series' and (card['score'] or 0) > 0
                    and (details.get('rating_changed') or details.get('rating_snapshot'))):
                order = details.get('episode_order') or AIRED
                entry = (SimpleNamespace(
                    rating_mode=row['tracked_rating_mode'],
                    manual_score=row['tracked_manual_score'],
                    season_scores=row['tracked_season_scores'],
                ) if row['has_tracked_entry'] else None)
                standalone = None
                season_rows = []
                for item in row.get('series_ratings') or ():
                    if item['season'] is None:
                        standalone = item['rating']
                    else:
                        season_rows.append((item['order'], item['season'], item['rating']))
                card['rating_breakdown'] = series_rating_breakdown(
                    order, entry=entry, standalone=standalone, season_rows=season_rows,
                )
        else:
            needs_query = True
        cards.append(card)
    if needs_query:
        await attach_series_ratings(db, cards)
    return cards


async def read(db, *, viewer_id, screen, games, owner_id=None, title=None, cursor=None, limit=60,
               version=None, ratings=True, home=False):
    params = dict(viewer=viewer_id if viewer_id is not None else -1, owner=owner_id, screen=screen, games=games,
                  today=date.today(), limit=limit, version=version)
    if title:
        params.update(kind=title[0], subject=title[1])
    if cursor:
        params.update(sort_at=cursor[0], card_id=cursor[1])
    rows = (await db.execute(_feed_query(session=version is not None, following=owner_id is None,
        title=title is not None, cursor=cursor is not None, home=home), params)).all()
    if not rows:
        raise invalid_session()
    info = rows[0]
    cards = None
    if info.ready:
        cards = [present(row, home=home) for row in rows if row.card_id is not None]
        if ratings:
            await attach_series_ratings(db, cards)
    return cards, (info.screen, info.games)


async def screen_title_sources(db, *, viewer_id, kind, media_id):
    """Resolve the latest source of each title milestone for each followed author.

    The title summary deliberately considers a subset of a window's events. An
    unrelated rating or progress event in the full card cannot replace it.
    """
    sources = text(f"""
        WITH authors AS MATERIALIZED ({_FOLLOWED}),
        state AS MATERIALIZED (
            SELECT EXISTS (SELECT FROM activity_card_backfill WHERE domain = 'screen' AND scanned_id = stop_id)
            AND NOT EXISTS (
                SELECT FROM activity_card_jobs j JOIN authors a USING (author_id)
                WHERE j.domain = 'screen' AND j.subject_id = :subject
                    AND (j.due_on IS NULL OR j.due_on <= :today)
            ) AS ready
        )
        SELECT state.ready, ranked.event_id FROM state LEFT JOIN LATERAL (
            SELECT DISTINCT ON (s.author_id, s.milestone) s.event_id
            FROM activity_title_sources s JOIN authors a USING (author_id)
            WHERE state.ready AND s.kind = :kind AND s.subject_id = :subject AND s.author_id <> :viewer
            ORDER BY s.author_id, s.milestone, s.sort_at DESC, s.event_id DESC
        ) ranked ON true
    """).columns(column('ready', Boolean), column('event_id', Integer)).subquery()
    rows = (await db.execute(select(TrackingActivity, User, UserProfileData, sources.c.ready)
        .select_from(sources).outerjoin(TrackingActivity, TrackingActivity.id == sources.c.event_id)
        .outerjoin(User, User.id == TrackingActivity.user_id)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()),
        {'viewer': viewer_id, 'kind': kind, 'subject': media_id, 'today': date.today()})).all()
    return [row[:3] for row in rows if row[0] is not None] if rows[0].ready else None

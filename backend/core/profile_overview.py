"""Deliver the visible Overview sections through one authorized entry point."""

import logging

from sqlalchemy import select, true

from core import activity_cards, activity_feed, profile_favorites, profile_overview_activity as activity, profile_overview_summary as summary
from core.game_access import allowed
from core.tracking_access import authorize_profile_context, profile_context_query
from core.tracking_projection import is_anime_data
from models import Media, User, UserProfileData
from models.base import MediaType
from models.tracking import TrackedEntry


logger = logging.getLogger(__name__)


async def optional(db, warm, load):
    if warm:
        return await load()
    try:
        async with db.begin_nested():
            return await load()
    except Exception as error:
        logger.warning('Overview section unavailable (%s)', type(error).__name__)
        return None


async def legacy_counts(db, row):
    data = Media.tmdb_data
    fields = ('genres', 'origin_country', 'production_countries', 'original_language')
    query = select(Media.media_type, *(data[key].label(key) for key in fields)).join(
        TrackedEntry, TrackedEntry.media_id == Media.id,
    ).where(TrackedEntry.user_id == row.id, Media.media_type.in_([MediaType.movie, MediaType.series]))
    counts = {'movies': 0, 'series': 0}
    for item in (await db.execute(query)).mappings():
        if row.show_anime or not is_anime_data(item):
            counts['movies' if item['media_type'] == MediaType.movie else 'series'] += 1
    return counts


async def read(db, background, username, viewer, show_screen, show_games):
    games_allowed = allowed(viewer)
    screen_join = true() if show_screen or viewer is None else User.id != viewer.id
    game_join = true() if show_games or viewer is None else User.id != viewer.id
    prepared = summary.enabled()
    favorites_prepared = profile_favorites.enabled()
    shared_enabled = activity_cards.enabled()
    query = profile_context_query(username, viewer).add_columns(
        UserProfileData.display_name.label('activity_display_name'),
    )
    if prepared:
        query = summary.with_summary(query, screen_join)
    if shared_enabled:
        query = query.add_columns(activity_feed.profile_projection(viewer_id=viewer.id if viewer else None,
            screen=show_screen, games=show_games, games_allowed=games_allowed))
    elif prepared:
        query = activity.with_activity(query, 'screen', screen_join)
        if games_allowed:
            query = activity.with_activity(query, 'game', game_join)
    if favorites_prepared:
        query = profile_favorites.with_cards(query, 'screen', screen_join)
        if games_allowed:
            query = profile_favorites.with_cards(query, 'game', game_join, limit=8)
    row = (await db.execute(query)).one_or_none()
    profile = authorize_profile_context(row, viewer)
    result = {'profile': profile, 'summaries': None, 'screen_favorites': [],
              'game_favorites': [], 'screen_activity': [], 'game_activity': []}
    screen_visible = show_screen or not profile['owner']
    games_visible = games_allowed and (show_games or not profile['owner'])
    shared = None
    if shared_enabled and row.shared_activity is not None:
        shared = await activity_feed.present_profile(db, row.shared_activity)
        for card in shared:
            if card['media']['type'] == 'game':
                result['game_activity'].append(card)
            else:
                for field in ('user_id', 'username', 'display_name', 'has_avatar'):
                    del card[field]
                result['screen_activity'].append(card)
    prepared_activity = prepared and not shared_enabled
    if screen_visible:
        result['summaries'] = await optional(db, prepared and row.summary is not None,
                                             lambda: summary.resolve(db, background, row, prepared))
        if result['summaries'] is None:
            profile['counts'] = await optional(db, False, lambda: legacy_counts(db, row))
        result['screen_favorites'] = await profile_favorites.resolve_screen(db, background, row, favorites_prepared)
        if shared is None:
            result['screen_activity'] = await activity.read(
                db, background, row.id, row.screen_activity if prepared_activity else None, 'screen',
                show_anime=row.show_anime, prepared=prepared_activity,
            )
    if games_visible:
        favorites = await optional(db, favorites_prepared and row.game is not None,
            lambda: profile_favorites.resolve_game(db, background, row, favorites_prepared, limit=8))
        result['game_favorites'] = favorites['items'] if favorites is not None else None
        if shared is None:
            game_payload = row.game_activity if prepared_activity else None
            cards = await optional(db, activity.usable(game_payload), lambda: activity.read(
                db, background, row.id, game_payload, 'game', show_anime=row.show_anime, prepared=prepared_activity,
            ))
            result['game_activity'] = activity.game_display(cards, row) if cards is not None else None
    return result

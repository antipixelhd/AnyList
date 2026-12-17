"""Deliver the visible Overview sections through one authorized entry point."""

import logging

from types import SimpleNamespace

from sqlalchemy import false, func, select, true
from sqlalchemy.orm import aliased

from core import activity_cards, activity_feed, profile_favorites, profile_overview_activity as activity, profile_overview_summary as summary
from core.game_access import allowed
from core.tracking_access import authorize_profile_context, profile_context_query
from core.tracking_projection import is_anime_data
from models import GlobalSettings, Media, User, UserProfileData, UserSettings
from models.base import MediaType, PrivacyLevel
from models.follows import Follow
from models.tracking import TrackedEntry, TrackingPreferences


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


def attach_overview_read(query, username: str, viewer_id: int):
    """Attach a warm Profile Overview read onto an outer viewer-context query."""
    target_user = aliased(User, name='overview_user')
    target_profile = aliased(UserProfileData, name='overview_profile')
    target_settings = aliased(UserSettings, name='overview_settings')
    target_prefs = aliased(TrackingPreferences, name='overview_prefs')

    is_owner = target_user.id == User.id
    can_view = is_owner | (target_profile.privacy_level == PrivacyLevel.public)
    viewer_show_screen = func.coalesce(TrackingPreferences.show_movies_series, true())
    viewer_show_games = func.coalesce(TrackingPreferences.show_games, true())
    viewer_games_allowed = func.coalesce(User.is_admin, false()) | func.coalesce(User.games_access, false())
    screen_join = target_user.id.is_not(None) & can_view & (viewer_show_screen | (target_user.id != User.id))
    game_join = target_user.id.is_not(None) & can_view & viewer_games_allowed & (viewer_show_games | (target_user.id != User.id))
    identity_sql = 'CAST(overview_user.id AS text)'

    following = select(Follow.id).where(
        Follow.follower_id == viewer_id, Follow.following_id == target_user.id,
    ).correlate(target_user).exists()
    follows_you = select(Follow.id).where(
        Follow.follower_id == target_user.id, Follow.following_id == viewer_id,
    ).correlate(target_user).exists()
    combined = select(target_prefs.combine_lists).where(
        target_prefs.user_id == target_user.id,
    ).correlate(target_user).scalar_subquery()

    query = (
        query.outerjoin(target_user, target_user.username == username)
        .outerjoin(target_profile, target_profile.user_id == target_user.id)
        .outerjoin(target_settings, target_settings.user_id == target_user.id)
        .add_columns(
            target_user.id.label('overview_id'),
            target_user.username.label('overview_username'),
            target_profile.privacy_level.label('overview_privacy_level'),
            target_profile.bio.label('overview_bio'),
            target_profile.profile_color.label('overview_profile_color'),
            target_profile.avatar_path.label('overview_avatar_path'),
            target_profile.background_url.label('overview_background_url'),
            target_profile.background_crop.label('overview_background_crop'),
            GlobalSettings.enable_logged_out_navigation.label('overview_guest_access'),
            GlobalSettings.image_cache_enabled.label('overview_image_cache_enabled'),
            GlobalSettings.show_anime.label('overview_show_anime'),
            following.label('overview_following'),
            follows_you.label('overview_follows_you'),
            combined.label('overview_combined'),
            target_settings.preferences.label('overview_preferences'),
            target_profile.display_name.label('overview_activity_display_name'),
        )
    )
    names = [
        'id', 'username', 'privacy_level', 'bio', 'profile_color', 'avatar_path',
        'background_url', 'background_crop', 'enable_logged_out_navigation',
        'image_cache_enabled', 'show_anime', 'following', 'follows_you', 'combined',
        'preferences', 'activity_display_name',
    ]
    prepared = summary.enabled()
    favorites_prepared = profile_favorites.enabled()
    shared_enabled = activity_cards.enabled()
    if prepared:
        query = summary.with_summary(query, screen_join, identity_sql=identity_sql)
        names.extend(('summary', 'summary_prepared'))
    if shared_enabled:
        query = query.add_columns(activity_feed.profile_projection(
            viewer_id=viewer_id, screen=True, games=True, games_allowed=True,
            owner_id_sql='overview_user.id',
            screen_sql='(coalesce(tracking_preferences.show_movies_series, true) OR overview_user.id <> users.id)',
            games_sql='((coalesce(users.is_admin, false) OR coalesce(users.games_access, false)) AND (coalesce(tracking_preferences.show_games, true) OR overview_user.id <> users.id))',
            allowed_sql="(overview_user.id = users.id OR overview_profile.privacy_level = 'public')",
        ))
        names.append('shared_activity')
    elif prepared:
        query = activity.with_activity(query, 'screen', screen_join, identity_sql=identity_sql)
        query = activity.with_activity(query, 'game', game_join, identity_sql=identity_sql)
        names.extend(('screen_activity', 'game_activity'))
    if favorites_prepared:
        query = profile_favorites.with_cards(query, 'screen', screen_join, identity_sql=identity_sql)
        names.append('screen')
        query = profile_favorites.with_cards(query, 'game', game_join, limit=8, identity_sql=identity_sql)
        names.extend(('game_prepared', 'game'))
    return query, names


def unpack_attached_overview(values, names):
    mapping = dict(zip(names, values))
    if mapping.get('id') is None:
        return None
    return SimpleNamespace(**mapping)


async def read(db, background, username, viewer, show_screen, show_games, prefetched=None):
    games_allowed = allowed(viewer)
    screen_join = true() if show_screen or viewer is None else User.id != viewer.id
    game_join = true() if show_games or viewer is None else User.id != viewer.id
    prepared = summary.enabled()
    favorites_prepared = profile_favorites.enabled()
    shared_enabled = activity_cards.enabled()
    if prefetched is not None:
        row = prefetched[0]
    else:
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

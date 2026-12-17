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
    from sqlalchemy import column, text as sql_text
    from sqlalchemy.dialects.postgresql import JSONB
    from core.media_images import IMAGE_POLICY_VERSION

    target_user = aliased(User, name='overview_user')
    target_profile = aliased(UserProfileData, name='overview_profile')
    target_settings = aliased(UserSettings, name='overview_settings')
    target_prefs = aliased(TrackingPreferences, name='overview_prefs')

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

    screen_sql = '(coalesce(tracking_preferences.show_movies_series, true) OR overview_user.id <> users.id)'
    games_sql = '((coalesce(users.is_admin, false) OR coalesce(users.games_access, false)) AND (coalesce(tracking_preferences.show_games, true) OR overview_user.id <> users.id))'
    allowed_sql = "(overview_user.id = users.id OR overview_profile.privacy_level = 'public')"

    doc_clauses = []
    if prepared:
        doc_clauses.append(f"({screen_sql} AND d.namespace = 'profile_overview' AND d.variant = 'summary' AND d.schema_version = {summary.VERSION})")
        if not shared_enabled:
            doc_clauses.append(f"({screen_sql} AND d.namespace = 'profile_overview' AND d.variant = 'screen_activity' AND d.schema_version = {activity.VERSION})")
            doc_clauses.append(f"({games_sql} AND d.namespace = 'profile_overview' AND d.variant = 'game_activity' AND d.schema_version = {activity.VERSION})")
    if favorites_prepared:
        doc_clauses.append(f"({screen_sql} AND d.namespace = 'profile_favorites' AND d.variant = 'screen' AND d.schema_version = {IMAGE_POLICY_VERSION})")
        doc_clauses.append(f"({games_sql} AND d.namespace = 'profile_favorites' AND d.variant = 'game' AND d.schema_version = {IMAGE_POLICY_VERSION})")
    if doc_clauses:
        docs_sub = sql_text(f"""
            SELECT jsonb_object_agg(d.namespace || ':' || d.variant, d.payload) AS docs
            FROM read_model_documents d
            WHERE overview_user.id IS NOT NULL
              AND {allowed_sql}
              AND d.identity = CAST(overview_user.id AS text)
              AND NOT d.deleted AND NOT d.stale
              AND ({' OR '.join(doc_clauses)})
        """).columns(column('docs', JSONB)).scalar_subquery()
        query = query.add_columns(docs_sub.label('overview_docs'))
        names.append('overview_docs')

    if shared_enabled:
        query = query.add_columns(activity_feed.profile_projection(
            viewer_id=viewer_id, screen=True, games=True, games_allowed=True,
            owner_id_sql='overview_user.id',
            screen_sql=screen_sql,
            games_sql=games_sql,
            allowed_sql=allowed_sql,
        ))
        names.append('shared_activity')
    return query, names


def unpack_attached_overview(values, names):
    mapping = dict(zip(names, values))
    if mapping.get('id') is None:
        return None
    docs = mapping.pop('overview_docs', None) or {}
    show_anime = bool(mapping.get('show_anime'))
    summary_doc = docs.get('profile_overview:summary')
    mapping['summary_prepared'] = summary_doc is not None
    mapping['summary'] = summary_doc['visible' if show_anime else 'filtered'] if summary_doc is not None else None
    screen_act = docs.get('profile_overview:screen_activity')
    mapping['screen_activity'] = (
        {'cards': screen_act['cards' if show_anime else 'filtered'], 'due': screen_act['due']}
        if screen_act is not None else None
    )
    mapping['game_activity'] = docs.get('profile_overview:game_activity')
    mapping['screen'] = docs.get('profile_favorites:screen')
    game_fav = docs.get('profile_favorites:game')
    mapping['game_prepared'] = game_fav is not None
    cards = game_fav.get('cards') if isinstance(game_fav, dict) else None
    mapping['game'] = {'total': len(cards), 'items': cards[:8]} if isinstance(cards, list) else None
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

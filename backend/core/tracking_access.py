"""Shared catalogue and public-profile access policy."""
from types import SimpleNamespace

from core.profile_images import background_url as profile_background_url
from core.profile_images import configured_background_url
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from models import GlobalSettings, User, UserProfileData, UserSettings
from models.base import PrivacyLevel
from core.settings_store import get_global_settings


SCREEN_WINDOW_AUTHORITY = """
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
),
"""

def authorized_screen_window_header(row, viewer):
    if row is None:
        raise HTTPException(404, 'Profile not found')
    if not row.owner and not row.public:
        raise HTTPException(403, 'This profile is private')
    if not viewer and not row.guest_access:
        raise HTTPException(401, 'Sign in to browse')
    profile = SimpleNamespace(user_id=row.id, background_url=row.background_url)
    return dict(id=row.id, username=row.username, display_name=row.username, bio=row.bio, owner=row.owner,
        following=row.following, follows_you=row.follows_you, combine_lists=row.combine_lists is not False,
        background_crop=row.background_crop, profile_color=row.profile_color or '#3db4f2', has_avatar=row.has_avatar,
        background_url=configured_background_url(profile, row))


async def profile_header(db, user, owner, viewer):
    """Focused shared header; neither personal entries nor provider payloads."""
    from models.follows import Follow
    from models.tracking import TrackingPreferences
    combined, following, follows_you = (await db.execute(select(
        select(TrackingPreferences.combine_lists).where(TrackingPreferences.user_id == user.id).scalar_subquery(),
        select(Follow.id).where(Follow.follower_id == (viewer.id if viewer else -1), Follow.following_id == user.id).exists(),
        select(Follow.id).where(Follow.follower_id == user.id, Follow.following_id == (viewer.id if viewer else -1)).exists(),
    ))).one()
    profile = user.profile
    return dict(id=user.id, username=user.username, display_name=user.display_name or user.username,
        bio=profile.bio if profile else None,
        profile_color=profile.profile_color if profile else '#3db4f2',
        background_crop=profile.background_crop if profile else None, background_url=await profile_background_url(db,profile), has_avatar=bool(profile and profile.avatar_path),
        owner=owner, following=following, follows_you=follows_you, combine_lists=combined is not False)


def profile_context_query(username, viewer, *, include_preferences=True):
    from models.follows import Follow
    from models.tracking import TrackingPreferences

    profile = UserProfileData
    viewer_id = viewer.id if viewer else None
    following = select(Follow.id).where(Follow.follower_id == viewer_id, Follow.following_id == User.id).exists()
    follows_you = select(Follow.id).where(Follow.follower_id == User.id, Follow.following_id == viewer_id).exists()
    combined = select(TrackingPreferences.combine_lists).where(TrackingPreferences.user_id == User.id).scalar_subquery()
    query = select(User.id, User.username, profile.privacy_level, profile.bio, profile.profile_color,
        profile.avatar_path, profile.background_url, profile.background_crop,
        GlobalSettings.enable_logged_out_navigation, GlobalSettings.image_cache_enabled, GlobalSettings.show_anime,
        following.label('following'), follows_you.label('follows_you'), combined.label('combined')
    ).select_from(User).outerjoin(profile, profile.user_id == User.id
    ).outerjoin(GlobalSettings, GlobalSettings.id == 1).where(User.username == username)
    if include_preferences:
        query = query.outerjoin(UserSettings, UserSettings.user_id == User.id).add_columns(UserSettings.preferences)
    return query


def authorize_profile_context(row, viewer):
    if row is None:
        raise HTTPException(404, 'Profile not found')
    owner = bool(viewer and viewer.id == row.id)
    if not owner and row.privacy_level != PrivacyLevel.public:
        raise HTTPException(403, 'This profile is private')
    if not viewer and not row.enable_logged_out_navigation:
        raise HTTPException(401, 'Sign in to browse')
    background = configured_background_url(SimpleNamespace(user_id=row.id, background_url=row.background_url), row)
    header = dict(id=row.id, username=row.username, display_name=row.username, bio=row.bio,
                  profile_color=row.profile_color or '#3db4f2', background_crop=row.background_crop,
                  background_url=background, has_avatar=bool(row.avatar_path), owner=owner, following=row.following,
                  follows_you=row.follows_you, combine_lists=row.combined is not False)
    return header


async def screen_window_context(db, username, viewer):
    """Load current profile access, header and screen categories in one statement."""
    row = (await db.execute(profile_context_query(username, viewer))).one_or_none()
    header = authorize_profile_context(row, viewer)
    return header, row.preferences, bool(row.show_anime)


async def catalog_access(db, viewer):
    if viewer:
        return
    settings = await get_global_settings(db)
    require_catalog_access(viewer, bool(settings and settings.enable_logged_out_navigation))


def require_catalog_access(viewer, allow_guests: bool) -> None:
    if viewer is None and not allow_guests:
        raise HTTPException(401, "Sign in to browse")


async def profile_access(db, username, viewer):
    user = (await db.execute(select(User).where(User.username == username).options(selectinload(User.profile)))).scalar_one_or_none()
    if not user:
        raise HTTPException(404, "Profile not found")
    owner = bool(viewer and viewer.id == user.id)
    if not owner and (not user.profile or user.profile.privacy_level != PrivacyLevel.public):
        raise HTTPException(403, "This profile is private")
    await catalog_access(db, viewer)
    return user, owner


async def anime_is_visible(db: AsyncSession) -> bool:
    settings=await db.get(GlobalSettings,1)
    return bool(settings and settings.show_anime)

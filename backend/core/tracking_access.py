"""Shared catalogue and public-profile access policy."""
from types import SimpleNamespace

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
        background_url=configured_background_url(profile, row), image_cache_enabled=bool(row.image_cache_enabled))


async def profile_header(db, user, owner, viewer):
    """Focused shared header; neither personal entries nor provider payloads."""
    from models.follows import Follow
    from models.tracking import TrackingPreferences
    combined, following, follows_you, cache_enabled = (await db.execute(select(
        select(TrackingPreferences.combine_lists).where(TrackingPreferences.user_id == user.id).scalar_subquery(),
        select(Follow.id).where(Follow.follower_id == (viewer.id if viewer else -1), Follow.following_id == user.id).exists(),
        select(Follow.id).where(Follow.follower_id == user.id, Follow.following_id == (viewer.id if viewer else -1)).exists(),
        select(GlobalSettings.image_cache_enabled).where(GlobalSettings.id == 1).scalar_subquery(),
    ))).one()
    profile = user.profile
    return dict(id=user.id, username=user.username, display_name=user.display_name or user.username,
        bio=profile.bio if profile else None,
        profile_color=profile.profile_color if profile else '#3db4f2',
        background_crop=profile.background_crop if profile else None, has_avatar=bool(profile and profile.avatar_path),
        background_url=configured_background_url(profile, SimpleNamespace(image_cache_enabled=cache_enabled)),
        image_cache_enabled=bool(cache_enabled),
        owner=owner, following=following, follows_you=follows_you, combine_lists=combined is not False)


async def screen_window_context(db, username, viewer):
    """Load current profile access, header and screen categories in one statement."""
    from models.follows import Follow
    from models.tracking import TrackingPreferences

    profile = UserProfileData
    viewer_id = viewer.id if viewer else None
    following = select(Follow.id).where(Follow.follower_id == viewer_id, Follow.following_id == User.id).exists()
    follows_you = select(Follow.id).where(Follow.follower_id == User.id, Follow.following_id == viewer_id).exists()
    combined = select(TrackingPreferences.combine_lists).where(TrackingPreferences.user_id == User.id).scalar_subquery()
    row = (await db.execute(select(User.id, User.username, profile.privacy_level, profile.bio, profile.profile_color,
        profile.avatar_path, profile.background_url, profile.background_crop, UserSettings.preferences,
        GlobalSettings.enable_logged_out_navigation, GlobalSettings.image_cache_enabled, GlobalSettings.show_anime,
        following.label('following'), follows_you.label('follows_you'), combined.label('combined')
    ).select_from(User).outerjoin(profile, profile.user_id == User.id
    ).outerjoin(UserSettings, UserSettings.user_id == User.id
    ).outerjoin(GlobalSettings, GlobalSettings.id == 1).where(User.username == username))).one_or_none()
    if row is None:
        raise HTTPException(404, 'Profile not found')
    owner = viewer_id == row.id
    if not owner and row.privacy_level != PrivacyLevel.public:
        raise HTTPException(403, 'This profile is private')
    if not viewer and not row.enable_logged_out_navigation:
        raise HTTPException(401, 'Sign in to browse')
    background = configured_background_url(SimpleNamespace(user_id=row.id, background_url=row.background_url), row)
    header = dict(id=row.id, username=row.username, display_name=row.username, bio=row.bio,
                  profile_color=row.profile_color or '#3db4f2', background_crop=row.background_crop,
                  background_url=background, has_avatar=bool(row.avatar_path), owner=owner, following=row.following,
                  follows_you=row.follows_you, combine_lists=row.combined is not False,
                  image_cache_enabled=bool(row.image_cache_enabled))
    return header, row.preferences, bool(row.show_anime)


async def catalog_access(db, viewer):
    if viewer:
        return
    settings = await get_global_settings(db)
    if not settings or not settings.enable_logged_out_navigation:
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

"""Shared settings lookup and metadata credential resolution.

Request lookups cache both present and missing values on the database session.
Sync callers with an already-loaded UserSettings row resolve the global fallback
afresh, preserving the lookup behavior of long-running jobs.
"""
from dataclasses import dataclass, field

from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from core.config import settings
from core.countries import country_code
from models.global_settings import GlobalSettings
from models.profile import UserProfileData
from models.users import User, UserSettings


@dataclass(frozen=True)
class ScreenDiscoverySettings:
    """Settings for one authorized discovery request, including server-only keys."""

    allow_guests: bool
    show_anime: bool
    country: str | None
    minimum_runtime: int | None
    excluded_categories: list[int] | None
    include_rereleases: bool
    tmdb_key: str | None = field(repr=False)
    mdblist_key: str | None = field(repr=False)
    membership_current: bool = False


async def screen_discovery_settings(db: AsyncSession, viewer: User | None, *, membership_revision=None) -> ScreenDiscoverySettings:
    # The anchor preserves one row for guests and installations without a global settings row.
    anchor = select(literal(1).label('id')).subquery()
    query = (select(GlobalSettings, anchor.c.id).select_from(anchor)
             .outerjoin(GlobalSettings, GlobalSettings.id == anchor.c.id)
             .options(load_only(GlobalSettings.enable_logged_out_navigation, GlobalSettings.show_anime,
                                GlobalSettings.tmdb_api_key, GlobalSettings.mdblist_api_key)))
    profile = vars(viewer).get('profile') if viewer else None
    load_profile = viewer is not None and 'profile' not in vars(viewer)
    if viewer:
        query = query.outerjoin(UserSettings, UserSettings.user_id == viewer.id).add_columns(
            UserSettings.tmdb_api_key.label('user_tmdb_key'), UserSettings.mdblist_api_key.label('user_mdblist_key'),
            UserSettings.preferences['include_rereleases'].label('include_rereleases'))
        if load_profile:
            query = query.outerjoin(UserProfileData, UserProfileData.user_id == viewer.id).add_columns(
                UserProfileData.country, UserProfileData.minimum_movie_runtime, UserProfileData.excluded_categories)
        if membership_revision:
            from core.screen_membership import is_current
            query = query.add_columns(is_current(viewer.id, GlobalSettings.show_anime, membership_revision)
                                      .label('membership_current'))
    row = (await db.execute(query)).one()
    global_settings = row[0]
    profile_fields = row if load_profile else profile
    country = profile_fields.country if profile_fields is not None else None
    return ScreenDiscoverySettings(
        allow_guests=bool(global_settings and global_settings.enable_logged_out_navigation),
        show_anime=bool(global_settings and global_settings.show_anime),
        country=country_code(country) if isinstance(country, str) else None,
        minimum_runtime=profile_fields.minimum_movie_runtime if profile_fields is not None else None,
        excluded_categories=profile_fields.excluded_categories if profile_fields is not None else None,
        include_rereleases=bool(viewer and row.include_rereleases),
        tmdb_key=(row.user_tmdb_key if viewer else None) or get_server_tmdb_key(global_settings),
        # Discovery uses the shared ranking feed first. Personal score refresh uses its own precedence.
        mdblist_key=(global_settings.mdblist_api_key if global_settings else None)
            or (row.user_mdblist_key if viewer else None),
        membership_current=bool(getattr(row, 'membership_current', False)),
    )


def get_server_tmdb_key(global_settings: GlobalSettings | None) -> str | None:
    return (global_settings.tmdb_api_key if global_settings else None) or settings.tmdb_api_key


def get_server_tvdb_credentials(global_settings: GlobalSettings | None) -> tuple[str | None, str | None]:
    if global_settings and global_settings.tvdb_api_key:
        return global_settings.tvdb_api_key, global_settings.tvdb_subscriber_pin
    return settings.tvdb_api_key, settings.tvdb_subscriber_pin


async def get_global_settings(db: AsyncSession, *, cached: bool = True) -> GlobalSettings | None:
    if cached and "global_settings" in db.info:
        return db.info["global_settings"]
    row = (await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))).scalar_one_or_none()
    if cached:
        db.info["global_settings"] = row
    return row


async def get_effective_tmdb_key(
    db: AsyncSession, user_settings: UserSettings | None, *, cached_global: bool = False,
) -> str | None:
    if user_settings and user_settings.tmdb_api_key:
        return user_settings.tmdb_api_key
    global_settings = await get_global_settings(db, cached=cached_global)
    return get_server_tmdb_key(global_settings)


async def get_user_tmdb_key(db: AsyncSession, user_id: int | None, *, cached: bool = True) -> str | None:
    if user_id is None:
        return get_server_tmdb_key(await get_global_settings(db, cached=cached))
    cache_key = f"tmdb_key_{user_id}"
    if cached and cache_key in db.info:
        return db.info[cache_key]
    api_key = (await db.execute(select(UserSettings.tmdb_api_key)
                               .where(UserSettings.user_id == user_id))).scalar_one_or_none()
    if not api_key:
        api_key = get_server_tmdb_key(await get_global_settings(db, cached=cached))
    if cached:
        db.info[cache_key] = api_key
    return api_key


def check_tmdb_key(api_key: str | None) -> bool:
    """The provider client can also use the configured environment fallback."""
    return bool(api_key or getattr(settings, "tmdb_api_key", None))


async def get_user_tvdb_key(db: AsyncSession, user_id: int) -> str | None:
    """Resolve the effective TVDB key (personal override, else server-wide) and
    register its subscriber PIN with the TVDB client so every downstream request
    for that key sends it on /login (#322/#325)."""
    from core import tvdb
    from models.global_settings import GlobalSettings
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    s = result.scalar_one_or_none()
    if s and s.tvdb_api_key:
        tvdb.set_subscriber_pin(s.tvdb_api_key, s.tvdb_subscriber_pin)
        return s.tvdb_api_key
    gs_result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
    gs = gs_result.scalar_one_or_none()
    key, pin = get_server_tvdb_credentials(gs)
    if key:
        tvdb.set_subscriber_pin(key, pin)
        return key
    return None

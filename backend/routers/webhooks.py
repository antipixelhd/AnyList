# ruff: noqa: F401,F821
"""FastAPI webhook routes and compatibility exports.

Provider-specific handlers live in :mod:`core.webhook_handlers`; route functions
remain here to preserve the public router and existing monkeypatch targets.
"""

from __future__ import annotations

import inspect

from core import db_queries
from core import enrichment
from core import show_metadata
from core import scrobble_delivery, settings_store, outbound_sync, watch_echo, webhook_payloads
import json
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, func
from sqlalchemy.exc import IntegrityError

from db import get_db
from dependencies import get_current_user_or_api_key
from models.media import Media
from models.show import Show
from models.collection import Collection, CollectionFile
from models.events import WatchEvent
from models.ratings import Rating
from models.users import User, UserSettings
from models.connections import MediaServerConnection
from models.scrobble_connection import ScrobbleConnection
from models.base import MediaType, CollectionSource
from models.playback_session import PlaybackSession
from models.playback_progress import PlaybackProgress
from models.library_selections import PlexLibrarySelection, JellyfinLibrarySelection, EmbyLibrarySelection
from core.enrichment import create_media_safely, enrich_media, enrich_media_safely
from core.episode_order import (
    ensure_episode_order_mapping_for_season,
    get_episode_order,
    get_mapping_by_tvdb_position,
    reconcile_divergent_episode_media,
)
from core.rewatch import record_rewatch_progress, get_active_rewatch
from core.watch_dedup import DEFAULT_DEDUP_WINDOW_MINUTES, dedup_window_from_settings, find_duplicate_watch_event
from models.rewatch import RewatchProgress
from core import tmdb

router = APIRouter()



from core import webhook_handlers as _webhook_handlers

globals().update(_webhook_handlers.exported_globals())
_IMPLEMENTATIONS = dict(_webhook_handlers._IMPLEMENTATIONS)

def _sync_facade_globals() -> None:
    for _name in _webhook_handlers._EXPORTED_NAMES:
        if _name not in globals():
            continue
        _value = globals()[_name]
        if getattr(_value, "_webhook_proxy", False) is True:
            _value = _IMPLEMENTATIONS.get(_name, _value)
        _webhook_handlers.set_global(_name, _value)

def _make_proxy(name, implementation):
    if inspect.iscoroutinefunction(implementation):
        async def proxy(*args, **kwargs):
            _sync_facade_globals()
            return await _IMPLEMENTATIONS[name](*args, **kwargs)
    else:
        def proxy(*args, **kwargs):
            _sync_facade_globals()
            return _IMPLEMENTATIONS[name](*args, **kwargs)
    proxy.__name__ = name
    proxy.__qualname__ = name
    proxy.__doc__ = implementation.__doc__
    proxy._webhook_proxy = True
    return proxy

for _name, _implementation in _IMPLEMENTATIONS.items():
    globals()[_name] = _make_proxy(_name, _implementation)

@router.post("/jellyfin")
async def jellyfin_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_jellyfin_webhook(request, db, api_key)



@router.post("/jellyfin/scrobble/{connection_id}")
async def jellyfin_scrobble_webhook(
    connection_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_jellyfin_scrobble_webhook(request, db, api_key, connection_id, source="jellyfin")



@router.post("/jellyfin/{connection_id}")
async def jellyfin_webhook_connection(
    connection_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_jellyfin_webhook(request, db, api_key, connection_id)


# Ã¢â€â‚¬Ã¢â€â‚¬ Emby Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬


@router.post("/emby")
async def emby_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_emby_webhook(request, db, api_key)



@router.post("/emby/scrobble/{connection_id}")
async def emby_scrobble_webhook(
    connection_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_jellyfin_scrobble_webhook(request, db, api_key, connection_id, source="emby")



@router.post("/emby/{connection_id}")
async def emby_webhook_connection(
    connection_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_emby_webhook(request, db, api_key, connection_id)


# Ã¢â€â‚¬Ã¢â€â‚¬ Plex Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬



@router.post("/plex")
async def plex_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_plex_webhook(request, db, api_key)



@router.post("/plex/scrobble/{connection_id}")
async def plex_scrobble_webhook(
    connection_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_plex_scrobble_webhook(request, db, api_key, connection_id)



@router.post("/plex/{connection_id}")
async def plex_webhook_connection(
    connection_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    api_key: str = Query(..., description="AnyList user API key"),
):
    return await _handle_plex_webhook(request, db, api_key, connection_id)


# Ã¢â€â‚¬Ã¢â€â‚¬ Kodi Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬



@router.post("/kodi")
async def kodi_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user_or_api_key),
):
    return await _handle_kodi_webhook(request, db, user)



@router.get("/kodi/history")
async def kodi_library_history(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user_or_api_key),
):
    movie_rows = (await db.execute(
        select(Media.tmdb_id, func.sum(WatchEvent.play_count).label("play_count"))
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user.id,
            Media.media_type == MediaType.movie,
            Media.tmdb_id.isnot(None),
        )
        .group_by(Media.tmdb_id)
    )).all()

    episode_rows = (await db.execute(
        select(Show.tmdb_id, Media.season_number, Media.episode_number, func.sum(WatchEvent.play_count).label("play_count"))
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .join(Show, Show.id == Media.show_id)
        .where(
            WatchEvent.user_id == user.id,
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.episode_number.isnot(None),
        )
        .group_by(Show.tmdb_id, Media.season_number, Media.episode_number)
    )).all()

    return {
        "movies": [{"tmdb_id": r.tmdb_id, "play_count": r.play_count} for r in movie_rows],
        "episodes": [{"show_tmdb_id": r.tmdb_id, "season_number": r.season_number, "episode_number": r.episode_number, "play_count": r.play_count} for r in episode_rows],
    }



@router.get("/kodi/ratings")
async def kodi_library_ratings(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user_or_api_key),
):
    """Item-level ratings for the signed-in user, shaped for the Kodi add-on to
    mirror back into its local library as ``userrating``. Movie and episode
    ratings only - season/show-level rows (``Rating.season_number`` or
    ``episode_order`` set) are left out."""
    movie_rows = (await db.execute(
        select(Media.tmdb_id, Rating.rating)
        .join(Rating, Rating.media_id == Media.id)
        .where(
            Rating.user_id == user.id,
            Rating.rating.isnot(None),
            Rating.season_number.is_(None),
            Rating.episode_order.is_(None),
            Media.media_type == MediaType.movie,
            Media.tmdb_id.isnot(None),
        )
    )).all()

    episode_rows = (await db.execute(
        select(Show.tmdb_id, Media.season_number, Media.episode_number, Rating.rating)
        .join(Rating, Rating.media_id == Media.id)
        .join(Show, Show.id == Media.show_id)
        .where(
            Rating.user_id == user.id,
            Rating.rating.isnot(None),
            Rating.season_number.is_(None),
            Rating.episode_order.is_(None),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.episode_number.isnot(None),
            Show.tmdb_id.isnot(None),
        )
    )).all()

    return {
        "movies": [{"tmdb_id": r.tmdb_id, "rating": r.rating} for r in movie_rows],
        "episodes": [
            {"show_tmdb_id": r.tmdb_id, "season_number": r.season_number,
             "episode_number": r.episode_number, "rating": r.rating}
            for r in episode_rows
        ],
    }



@router.post("/kodi/rating")
async def kodi_rating(
    payload: KodiRatingPayload,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user_or_api_key),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))
    settings = settings_result.scalar_one_or_none()
    tmdb_key = await settings_store.get_effective_tmdb_key(db, settings)

    data = {
        "media_type": payload.media_type,
        "title": payload.title or "",
        "year": payload.year,
        "tmdb_id": payload.tmdb_id,
        "imdb_id": payload.imdb_id,
        "tvdb_id": payload.tvdb_id,
        "series_name": payload.series_name,
        "season_number": payload.season_number,
        "episode_number": payload.episode_number,
    }
    media = await find_or_create_media_kodi(data, db, api_key=tmdb_key, user_id=user.id)
    if media is None:
        raise HTTPException(status_code=422, detail="Could not identify media")

    existing_result = await db.execute(
        select(Rating).where(Rating.media_id == media.id, Rating.user_id == user.id)
    )
    existing = existing_result.scalar_one_or_none()
    if existing:
        existing.rating = payload.rating
        existing.rated_at = datetime.utcnow()
    else:
        db.add(Rating(media_id=media.id, user_id=user.id, rating=payload.rating))
    await db.commit()
    return {"status": "ok"}


class KodiRatingPayload(BaseModel):
    tmdb_id: Optional[str] = None
    tvdb_id: Optional[str] = None
    imdb_id: Optional[str] = None
    title: Optional[str] = None
    year: Optional[int] = None
    media_type: str
    rating: float
    series_name: Optional[str] = None
    season_number: Optional[int] = None
    episode_number: Optional[int] = None

# ruff: noqa
from core.api_roles import reader
from core import media_presentation
from core import arr_settings
from core import show_metadata
from core.descriptive_metadata import tvdb_fields
from core import settings_store
import asyncio
from datetime import datetime, date, timezone
from typing import Annotated
from pydantic import BaseModel
from fastapi import APIRouter, BackgroundTasks, Depends, Query, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import select, update, func, case, cast as sa_cast, Text, or_, and_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased
from models.events import WatchEvent
from models.collection import Collection, CollectionFile
from models.ratings import Rating
from models.lists import List as UserList, ListItem
from db import get_db, engine
from models.media import Media
from models.base import CollectionSource, MediaType
from models.show import Show as ShowModel
from models.sync import SyncJob, SyncStatus
from models.users import User, UserSettings
from models.episode_order import EpisodeOrderMapping, UserShowEpisodeOrder
from models.rewatch import RewatchProgress
from dependencies import get_current_user, get_current_user_or_api_key, ANON_USER_ID
from core import tmdb
from core import tvdb as tvdb_client
from core.episode_order import (
    ensure_episode_order_mapping,
    get_episode_order,
    reconcile_divergent_episode_media,
    validate_episode_order,
    ORDER_AIRED,
    normalize_order_key,
    is_aired_order,
    resolve_order_key,
    resolve_display_to_canonical,
    list_available_orders,
    build_order_positions,
    get_position_maps,
    _tvdb_season_type,
)
from core.enrichment import (
    tmdb_season_covers,
    enrich_episode_from_tvdb,
    apply_media_change_safely,
    is_unmapped_tvdb_episode,
)
from core.identity import link_show_ids
from core.rewatch import (
    capped_season_episode_counts,
    total_aired_episodes,
    get_active_rewatch,
    get_rewatch_progress_media_ids,
)
from core.translations import (
    get_user_metadata_language,
    get_media_translations,
    get_show_translations,
    upsert_media_translation,
    upsert_show_translation,
    apply_translations,
)
from core.fast_json import FastJSONRoute

class EpisodeOrderRequest(BaseModel):
    # `episode_order` kept as the field name for frontend compatibility; its
    # value is now a full order key ("tmdb:aired", "tvdb:dvd", "tmdb:group:123",
    # or the legacy "tmdb"/"tvdb" which normalise on the way in).
    episode_order: str
    order_label: str | None = None
    force_refresh: bool = False

from core.fast_json import FastJSONRoute
from core.shows_services import FUNCTION_MODULES, MODULES, _EXPORTED_NAMES, set_global, _EXPORTED_NAMES, set_global
router = APIRouter(route_class=FastJSONRoute)

_SERVICE_MODULES = list(MODULES)
_WRAPPER_NAMES = set()

def _sync_compat():
    for _name in _EXPORTED_NAMES:
        if _name in globals() and _name not in _WRAPPER_NAMES:
            set_global(_name, globals()[_name])

def _invoke_sync(_name, *args, **kwargs):
    _sync_compat()
    return getattr(FUNCTION_MODULES[_name], _name)(*args, **kwargs)

async def _invoke_async(_name, *args, **kwargs):
    _sync_compat()
    return await getattr(FUNCTION_MODULES[_name], _name)(*args, **kwargs)


async def _enrich_tvdb_seasons(seasons: list[dict], mappings: list[EpisodeOrderMapping], *, tvdb_api_key: str, tvdb_language: str | None, series_tmdb_id: int | None, tmdb_api_key: str | None, metadata_language: str | None) -> tuple[list[dict], dict]:
    return await _invoke_async('_enrich_tvdb_seasons', seasons, mappings, tvdb_api_key=tvdb_api_key, tvdb_language=tvdb_language, series_tmdb_id=series_tmdb_id, tmdb_api_key=tmdb_api_key, metadata_language=metadata_language)

def format_show(show: ShowModel) -> dict:
    return _invoke_sync('format_show', show)

@router.get('')
async def list_shows(db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key), sort: str=Query(default='title'), page: int=Query(1, ge=1), page_size: int=Query(30, ge=1, le=100), genre: list[str]=Query(default=[]), year: list[int]=Query(default=[]), status: list[str]=Query(default=[]), watched: list[str]=Query(default=[]), in_list: str | None=Query(None)):
    return await _invoke_async('list_shows', db, current_user, sort, page, page_size, genre, year, status, watched, in_list)

@router.get('/years')
async def list_show_years(db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('list_show_years', db, current_user)

async def _run_episode_order_mapping(user_id: int, job_id: int, series_tmdb_id: int, order_key: str, order_label: str | None, tmdb_api_key: str, tvdb_api_key: str | None, force_refresh: bool) -> None:
    return await _invoke_async('_run_episode_order_mapping', user_id, job_id, series_tmdb_id, order_key, order_label, tmdb_api_key, tvdb_api_key, force_refresh)

@router.get('/episode-order/jobs/{job_id}')
async def get_episode_order_job(job_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_episode_order_job', job_id, db, current_user)

async def _tvdb_season_art(db: AsyncSession, user_id: int, order_key: str, tvdb_id: int | None) -> dict[int, dict]:
    return await _invoke_async('_tvdb_season_art', db, user_id, order_key, tvdb_id)

def _remap_show_seasons(payload: dict, by_canonical: dict, season_art: dict[int, dict] | None=None) -> None:
    return _invoke_sync('_remap_show_seasons', payload, by_canonical, season_art)

async def _resolve_ordered_season(db: AsyncSession, series_tmdb_id: int, order_key: str, display_season: int, api_key: str, metadata_lang: str | None, season_art: dict[int, dict] | None=None) -> tuple[dict, set[tuple[int, int]]] | None:
    return await _invoke_async('_resolve_ordered_season', db, series_tmdb_id, order_key, display_season, api_key, metadata_lang, season_art)

@router.get('/{series_tmdb_id}/episode-orders')
async def get_episode_orders(series_tmdb_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_episode_orders', series_tmdb_id, db, current_user)

@router.post('/{series_tmdb_id}/episode-order')
async def set_show_episode_order(series_tmdb_id: int, body: EpisodeOrderRequest, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user)):
    return await _invoke_async('set_show_episode_order', series_tmdb_id, body, background_tasks, db, current_user)

@router.get('/{series_tmdb_id}/episode-order/job')
async def get_active_episode_order_job(series_tmdb_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_active_episode_order_job', series_tmdb_id, db, current_user)

@router.get('/{series_tmdb_id}')
@reader
async def get_show(series_tmdb_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_show', series_tmdb_id, db, current_user)

@router.get('/{series_tmdb_id}/recommendations')
async def get_show_recommendations(series_tmdb_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_show_recommendations', series_tmdb_id, db, current_user)

@router.get('/{series_tmdb_id}/season/{season_number}')
async def get_show_season(series_tmdb_id: int, season_number: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_show_season', series_tmdb_id, season_number, db, current_user)

@router.get('/{series_tmdb_id}/season/{season_number}/{episode_number}')
async def get_episode_detail(series_tmdb_id: int, season_number: int, episode_number: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_episode_detail', series_tmdb_id, season_number, episode_number, db, current_user)

@router.post('/{series_tmdb_id}/refresh')
async def refresh_show_metadata(series_tmdb_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user)):
    return await _invoke_async('refresh_show_metadata', series_tmdb_id, db, current_user)

async def _load_tvdb_show(tvdb_id: int, db: AsyncSession, current_user: User | None):
    return await _invoke_async('_load_tvdb_show', tvdb_id, db, current_user)

@router.get('/tvdb/{tvdb_id}/redirect-target')
async def tvdb_redirect_target(tvdb_id: int, db: Annotated[AsyncSession, Depends(get_db, scope='function')], current_user: Annotated[User | None, Depends(get_current_user_or_api_key)], response: Response) -> dict[str, str | int | None]:
    return await _invoke_async('tvdb_redirect_target', tvdb_id, db, current_user, response)

@router.get('/tvdb/{tvdb_id}')
async def get_tvdb_show(tvdb_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_tvdb_show', tvdb_id, db, current_user)

@router.get('/tvdb/{tvdb_id}/season/{season_number}')
async def get_tvdb_season(tvdb_id: int, season_number: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_tvdb_season', tvdb_id, season_number, db, current_user)

@router.get('/tvdb/{tvdb_id}/season/{season_number}/episode/{episode_number}')
async def get_tvdb_episode(tvdb_id: int, season_number: int, episode_number: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('get_tvdb_episode', tvdb_id, season_number, episode_number, db, current_user)

@router.post('/tvdb/{tvdb_id}/refresh')
async def refresh_tvdb_show_metadata(tvdb_id: int, db: AsyncSession=Depends(get_db, scope='function'), current_user: User=Depends(get_current_user)):
    return await _invoke_async('refresh_tvdb_show_metadata', tvdb_id, db, current_user)

_WRAPPER_NAMES = {'_enrich_tvdb_seasons','format_show','list_shows','list_show_years','_run_episode_order_mapping','get_episode_order_job','_tvdb_season_art','_remap_show_seasons','_resolve_ordered_season','get_episode_orders','set_show_episode_order','get_active_episode_order_job','get_show','get_show_recommendations','get_show_season','get_episode_detail','refresh_show_metadata','_load_tvdb_show','tvdb_redirect_target','get_tvdb_show','get_tvdb_season','get_tvdb_episode','refresh_tvdb_show_metadata'}

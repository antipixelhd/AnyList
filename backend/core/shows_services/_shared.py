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

__all__ = [name for name in globals() if not name.startswith("__")]

# ruff: noqa: F401,F821
"""Shared webhook dependencies and state."""

from . import _shared

globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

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

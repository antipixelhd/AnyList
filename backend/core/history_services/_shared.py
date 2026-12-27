# ruff: noqa: F401,F403,F405,F722,F811
from core import media_presentation
from core import enrichment
from core import show_metadata
from core import watch_delivery
from core import trakt_auth
from core import settings_store
import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, or_, select, desc, func, delete, case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload, aliased
from db import get_db, AsyncSessionLocal
from models.media import Media
from models.show import Show
from models.events import WatchEvent
from models.playback_session import PlaybackSession
from models.playback_progress import PlaybackProgress
from models.collection import Collection
from models.base import MediaType
from models.users import UserSettings
from models.rewatch import ShowRewatch, RewatchProgress
from models.ratings import Rating
from models.tracking import TrackedEntry, TrackingDeletion

from core.episode_order import get_order_keys_for_series, get_positions_for_series, canonical_pairs_for_display_season, normalize_order_key, is_aired_order
from core.translations import get_user_metadata_language, get_media_translations, apply_translations, get_show_translations
from core.rewatch import get_active_rewatch, record_rewatch_progress, get_already_watched_for_bulk_mark, capped_season_episode_counts
from core.watch_dedup import get_dedup_window_minutes, find_duplicate_watch_event
from core.enrichment import create_media_safely

from dependencies import get_current_user_or_api_key
from core.watch_dates import inferred_watch_datetime, normalize_watch_datetime
from models.users import User
import core.trakt as trakt_client

from core.fast_json import FastJSONRoute
router = APIRouter(route_class=FastJSONRoute)
logger = logging.getLogger(__name__)












# How recently a completed WatchEvent must have landed for the "rate it now"
# popup to still be worth showing when a session drops off the Now Playing bar.
RATE_PROMPT_WINDOW = timedelta(minutes=15)










# Shows whose stored status says they're finished can never gain a new episode.
# Revivals (e.g. Futurama) are caught by main.py's daily metadata sweep flipping
# this status back within a day (#307).
FINAL_STATUSES = {"Ended", "Canceled"}

# How stale a show's tmdb_data snapshot may get before Next Up stops trusting it
# and re-fetches live. The daily sweep rewrites every snapshot roughly every
# 24h, so while it's running this threshold is never reached and the request
# path stays fetch-free; if the sweep is down, each show degrades to one live
# fetch per ~26h instead of the snapshot going permanently stale (#287).
_NEXT_UP_SNAPSHOT_MAX_AGE = timedelta(hours=26)






















import schemas
from core import tmdb
from core.enrichment import enrich_media, enrich_episode_from_tvdb, is_unmapped_tvdb_episode, enrich_media_safely
from core.identity import find_media, find_show, link_show_ids
from datetime import datetime
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm.attributes import flag_modified








# Concurrency for the "Refresh from TMDB" fan-out. TMDB's rate limit is ~50
# req/s; 10 in flight with typical latency stays comfortably under it.
_NEXT_UP_REFRESH_CONCURRENCY = 10
# Commit every N completed shows so a mid-refresh disconnect (big library, slow
# TMDB) still persists most of the work instead of throwing all of it away.
_NEXT_UP_REFRESH_COMMIT_EVERY = 20


























_PROGRESS_SORTS = (
    "recent", "watch_asc", "watch_desc",
    "collection_asc", "collection_desc", "remaining", "title",
)






























# ---------------------------------------------------------------------------
# Manual scrobble session endpoints
# ---------------------------------------------------------------------------

__all__ = [name for name in globals() if name not in {"__builtins__", "__all__"}]

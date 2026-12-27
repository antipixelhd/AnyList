# ruff: noqa: F401,F403,F405,F722,F811
from core.api_roles import reader
from core import media_presentation
from core import arr_settings
from core import outbound_sync
from core import settings_store
from functools import partial
import asyncio
import httpx
import logging
import re
import urllib.parse
from typing import Annotated, Optional

logger = logging.getLogger(__name__)
from pydantic import BaseModel
from fastapi import APIRouter, Depends, Header, Query, HTTPException, Request
from fastapi.responses import Response
from starlette.background import BackgroundTask
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, and_, delete, func, cast as sa_cast, Text, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload





from db import get_db
from models.media import Media
from models.collection import Collection, CollectionFile
from models.events import WatchEvent
from models.base import MediaType, CollectionSource
from models.lists import List as UserList, ListItem
from models.media_request import MediaRequest, RequestStatus
from core.episode_order import (
    canonical_pairs_for_display_season,
    normalize_order_key,
    is_aired_order,
)
from core.fast_json import FastJSONRoute
from core import tmdb
from core.principal_credits import remote_person_kind
from core.identity import find_media
from core.networks import search_curated_networks
from core.translations import (
    get_user_metadata_language,
    get_media_translations,
    upsert_media_translation,
    apply_translations,
)
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user, ANON_USER_ID, require_admin
from models.users import User, UserSettings
from models.show import Show as ShowModel

router = APIRouter(route_class=FastJSONRoute)
_PLAYABLE_COLLECTION_SOURCES = {
    CollectionSource.jellyfin,
    CollectionSource.emby,
    CollectionSource.plex,
}














# Point-in-time snapshot of trending titles, used as the poster-wall fallback
# for instances with no TMDB key configured (or when a live fetch fails), so
# the logged-out landing page still shows real posters instead of abstract
# tiles. Will look dated over time - that's an acceptable tradeoff since it's
# only ever a fallback.


# in_list = in|out: membership of any of the user's lists (#255).


from sqlalchemy import delete as sa_delete
from pydantic import BaseModel as PydanticModel






# TMDB watch provider IDs for reference:
# Netflix=8, Amazon Prime=9, Apple TV+=350, Disney+=337, Max=1899, Hulu=15








































from fastapi.responses import FileResponse, RedirectResponse





_RPDB_PROVIDERS = {"tmdb", "tvdb", "imdb"}
_RPDB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,64}$")
_RPDB_CLIENT: httpx.AsyncClient | None = None

__all__ = [name for name in globals() if name not in {"__builtins__", "__all__"}]

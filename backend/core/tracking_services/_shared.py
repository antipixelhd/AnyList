# ruff: noqa
from core.api_roles import reader
from core.profile_images import background_url as profile_background_url
import asyncio
from core.catalog_search import browse_result_filters, result_filters
from core.discovery_policy import screen_thresholds
from core.contributor_browse import StaffJob
from core import settings_store, season_releases, tracking_projection
import base64
import binascii
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, delete, or_, func, case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, undefer
from db import get_db
from dependencies import get_current_user, get_current_user_or_api_key, get_tracking_write_user, get_optional_user, get_optional_user_or_api_key, invalid_session, oauth2_scheme, oauth2_scheme_optional, strict_session_claims, _work_user
from core.tracking_rules import TrackingStatus, normalize_score, effective_score, default_dates
from core.status_provenance import mark_status_change
from core.series_editor import SeriesEditorContext, SeriesEditorPatch, editor_context as series_editor_context, editor_summary
from core.season_completion import BulkWatch, membership_key
from models import Media, User, UserSettings, UserProfileData, Follow, Rating, Show, WatchEvent, Collection, CollectionFile, PlaybackProgress, PlaybackSession, MediaServerConnection, List, ListItem, ShowRewatch
from models.base import MediaType, PrivacyLevel
from models.tracking import MediaFavorite, TrackedEntry, TrackingActivity, TrackingDeliveryJob, TrackingDeletion, TrackingPreferences, SyncReview, StreamBaseline, ProviderIgnore, ProviderMatch, StreamAction, CloudAction
from models.sync import SyncJob
from schemas_list_categories import CategoryPatch, CategoryPresentation
from schemas_statistics import MediaScope, OverviewResponse, ScreenStatsSection, StudioDetail, PersonDetail, StatisticsRefresh
from schemas_contributors import (
    ContributorAvailability, ContributorEpisodeCredits, ContributorImages, ContributorKind,
    ContributorMediaScope, ContributorPage, ListScope, PersonCreditRole,
)
from core.contributor_details import read_contributor_details
from core.title_detail_reader import (
    attach_title_read as attach_title_read,
    detail_seasons,
    read_title,
    unpack_attached_title as unpack_attached_title,
)
from core.tracking_access import catalog_access, profile_access, anime_is_visible, require_catalog_access
from core.fast_json import FastJSONRoute
from core.notification_feed import review_priority, connection_failure_events, review_feed_data

CategoryDB = Annotated[AsyncSession, Depends(get_db, scope="function")]

CategoryViewer = Annotated[User, Depends(get_current_user)]

class PreferencePatch(BaseModel):
    watch_state_sync: Literal['conservative', 'immediate'] | None = None
    auto_confirm: bool | None = None
    auto_approve_uncertain_resume: bool | None = None
    combine_lists: bool | None = None
    show_movies_series: bool | None = None
    show_games: bool | None = None
    show_game_achievements: bool | None = None
    show_list_counts: bool | None = None
    hide_erotic_games: bool | None = None
    default_sort: Literal['title', 'score', 'progress', 'updated'] | None = None
    low_priority_notifications: bool | None = None
    low_priority_retention_days: int | None = Field(None, ge=1, le=90)
    show_new_ratings_popup: bool | None = None
    show_season_rating_popup: bool | None = None
    new_season_release_dates: bool | None = None
    new_season_releases: bool | None = None
    game_release_dates: bool | None = None
    game_releases: bool | None = None
    game_dlc_announcements: bool | None = None
    remove_specials_seasons: bool | None = None
    include_rereleases: bool | None = None
    hide_ai_artwork: bool | None = None
    hide_ai_voices: bool | None = None
    hide_ai_music: bool | None = None

class SeenReviews(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=100)

class ReviewResolution(BaseModel):
    action: Literal['confirm','keep','change','match','ignore','add_watching','add_planning']
    status: TrackingStatus | None = None
    media_id: int | None = None
    related_review_ids: list[int] = Field(default_factory=list, max_length=99)

class FavoriteOrderBody(BaseModel):
    media_ids: list[int] = Field(max_length=5000)

    @field_validator("media_ids")
    @classmethod
    def unique_media_ids(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("media_ids must not contain duplicates")
        return value

class LibraryIntentPatch(BaseModel):
    in_library: bool

class EntryPatch(BaseModel):
    series_editor: SeriesEditorPatch | None = None
    status: TrackingStatus | None = None
    manual_score: float | None = None
    rating_mode: Literal["manual", "average"] | None = None
    season_scores: dict[int, float | None] | None = None
    favorite: bool | None = None
    notes: str | None = Field(None, max_length=10000)
    start_date: date | None = None
    finish_date: date | None = None
    rewatch_count: int | None = Field(None, ge=0, le=10000)
    progress: int | None = Field(None, ge=0)
    confirm_rollback: bool = False
    mark_released_watched: bool = False

    @field_validator("manual_score")
    @classmethod
    def score(cls, value):
        return normalize_score(value, 0.1)

    @field_validator("season_scores")
    @classmethod
    def seasons(cls, value):
        if value is None:
            return value
        if any(k < 0 or k > 1000 for k in value):
            raise ValueError("Invalid season")
        return {str(k): normalize_score(v, 0.1) for k, v in value.items()}

class ExternalEntryPatch(BaseModel):
    """Narrow write surface for scoped external API credentials."""
    model_config = {"extra": "forbid"}
    status: TrackingStatus | None = None
    progress: int | None = Field(None, ge=0)
    manual_score: float | None = None
    rating_mode: Literal["manual", "average"] | None = None
    season_scores: dict[int, float | None] | None = None

    @field_validator("manual_score")
    @classmethod
    def score(cls, value):
        return normalize_score(value, 0.5)

    @field_validator("season_scores")
    @classmethod
    def seasons(cls, value):
        if value is None:
            return value
        if any(k < 0 or k > 1000 for k in value):
            raise ValueError("Invalid season")
        return {str(k): normalize_score(v, 0.5) for k, v in value.items()}

ScreenListDB = Annotated[AsyncSession, Depends(get_db, scope="function")]

ScreenListViewer = Annotated[User | None, Depends(get_optional_user_or_api_key)]

ScreenListScope = Literal['movie', 'series', 'all']

class BrowseContextItem(BaseModel):
    id: int | None = Field(None, gt=0)
    tmdb_id: int | None = Field(None, gt=0)
    type: Literal['movie', 'series']

class BrowseContextRequest(BaseModel):
    items: list[BrowseContextItem] = Field(max_length=80)

class SeasonProgressPatch(BaseModel):
    watched: bool
    confirm_rollback: bool = False

class EpisodeProgressPatch(BaseModel):
    model_config = {'extra':'forbid'}
    watched: bool
    confirm_rollback: bool = False

__all__ = [name for name in globals() if not name.startswith("__")]

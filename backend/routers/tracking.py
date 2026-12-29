# ruff: noqa
"""Tracked lists are independent of connected streaming-library membership."""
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

from core.fast_json import FastJSONRoute
from core.tracking_services import FUNCTION_MODULES, MODULES, _EXPORTED_NAMES, set_global, _EXPORTED_NAMES, set_global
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


@router.get('/list-categories/{domain}')
async def category_preferences(domain: Literal['game', 'screen'], db: CategoryDB, viewer: CategoryViewer, response: Response) -> CategoryPresentation:
    return await _invoke_async('category_preferences', domain, db, viewer, response)

@router.patch('/list-categories/{domain}')
async def update_category_preferences(domain: Literal['game', 'screen'], body: CategoryPatch, db: CategoryDB, viewer: CategoryViewer, response: Response) -> CategoryPresentation:
    return await _invoke_async('update_category_preferences', domain, body, db, viewer, response)

@router.delete('/entry/{media_id}')
async def remove_entry(media_id: int, confirmed: bool=False, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('remove_entry', media_id, confirmed, db, viewer)

@router.post('/import-history')
async def import_history(db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('import_history', db, viewer)

@router.get('/preferences')
async def preferences(db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('preferences', db, viewer)

@router.patch('/preferences')
async def set_preferences(body: PreferencePatch, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('set_preferences', body, background_tasks, db, viewer)

@router.get('/upcoming-seasons')
async def upcoming_seasons(db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('upcoming_seasons', db, viewer)

def group_outbound_delivery(stream_actions, cloud_actions, review_rows, markers, connection_names, library_actions=(), watch_intents=()):
    return _invoke_sync('group_outbound_delivery', stream_actions, cloud_actions, review_rows, markers, connection_names, library_actions, watch_intents)

@router.get('/notifications')
async def notifications(db: CategoryDB, viewer: CategoryViewer, response: Response) -> dict:
    return await _invoke_async('notifications', db, viewer, response)

@router.get('/recent-events')
async def recent_events(db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('recent_events', db, viewer)

@router.post('/recent-events/seen')
async def mark_events_seen(body: SeenReviews, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('mark_events_seen', body, db, viewer)

@router.delete('/recent-events/{event_id}')
async def dismiss_event(event_id: int, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('dismiss_event', event_id, db, viewer)

@router.get('/provider-ignores')
async def provider_ignores(db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('provider_ignores', db, viewer)

@router.delete('/provider-ignores/{ignore_id}')
async def remove_provider_ignore(ignore_id: int, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('remove_provider_ignore', ignore_id, db, viewer)

@router.post('/game-release-notifications/{work_id}/ignore')
async def ignore_game_release_notifications(work_id: int, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('ignore_game_release_notifications', work_id, db, viewer)

@router.post('/recent-events/{event_id}')
async def resolve_event(event_id: int, body: ReviewResolution, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('resolve_event', event_id, body, background_tasks, db, viewer)

@router.get('/people/{username}/header')
async def person_header(username: str, db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('person_header', username, db, viewer)

@router.get('/people/{username}/social')
async def person_social(username: str, background: BackgroundTasks, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], response: Response) -> dict:
    return await _invoke_async('person_social', username, background, db, viewer, response)

@router.get('/people/{username}/favorites')
async def people_favorites(username: str, response: Response, background: BackgroundTasks, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], show_screen: bool=True, show_games: bool=True, game_offset: Annotated[int, Query(ge=0)]=0):
    return await _invoke_async('people_favorites', username, response, background, db, viewer, show_screen, show_games, game_offset)

@router.get('/people/{username}')
async def person(username: str, background: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('person', username, background, db, viewer)

@router.put('/favorites/order')
async def reorder_favorites(body: FavoriteOrderBody, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('reorder_favorites', body, db, viewer)

@router.get('/quick-search/local')
@reader
async def quick_search_local(db: CategoryDB, viewer: CategoryViewer, response: Response, q: Annotated[str, Query(max_length=100)], screen: bool=True, games: bool=True, area: Literal['titles', 'contributors', 'all']='titles') -> dict:
    return await _invoke_async('quick_search_local', db, viewer, response, q, screen, games, area)

@router.get('/quick-search/contributors')
@reader
async def quick_search_contributors(db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)], q: Annotated[str, Query(max_length=100)]='', kind: Literal['all', 'people', 'actor', 'staff', 'studio']='all', work_domain: Literal['all', 'movies_series', 'game']='all', group_people: bool=False, unfiltered: bool=False, search_id: Annotated[str | None, Query(pattern='^[a-zA-Z0-9-]{16,64}$')]=None, search_generation: Annotated[int, Query(ge=0, le=9007199254740991)]=0) -> dict:
    return await _invoke_async('quick_search_contributors', db, viewer, q, kind, work_domain, group_people, unfiltered, search_id, search_generation)

@router.delete('/quick-search/demand/{search_id}')
async def release_search_demand(db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)], search_id: Annotated[str, Path(pattern='^[a-zA-Z0-9-]{16,64}$')], generation: Annotated[int, Query(ge=0, le=9007199254740991)]) -> dict:
    return await _invoke_async('release_search_demand', db, viewer, search_id, generation)

@router.get('/people-search')
async def people_search(q: str=Query('', max_length=100), db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('people_search', q, db, viewer)

@router.post('/people/{username}/follow')
async def follow_person(username: str, background: BackgroundTasks, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('follow_person', username, background, db, viewer)

@router.delete('/people/{username}/follow')
async def unfollow_person(username: str, background: BackgroundTasks, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('unfollow_person', username, background, db, viewer)

@router.get('/library')
async def library(db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('library', db, viewer)

@router.get('/library/{media_id}')
@reader
async def get_library_state(media_id: int, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('get_library_state', media_id, db, viewer)

@router.put('/library/{media_id}')
async def update_library_state(media_id: int, body: LibraryIntentPatch, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('update_library_state', media_id, body, background_tasks, db, viewer)

@router.post('/library/{media_id}/retry')
async def retry_library_delivery(media_id: int, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('retry_library_delivery', media_id, db, viewer)

@router.patch('/entry/{media_id}/external')
async def save_external_entry(media_id: int, body: ExternalEntryPatch, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_tracking_write_user)):
    return await _invoke_async('save_external_entry', media_id, body, background_tasks, db, viewer)

@router.get('/contributors/{kind}/{contributor_key}/images')
async def contributor_portraits(kind: Literal['person', 'actor', 'staff'], contributor_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user)]) -> ContributorImages:
    return await _invoke_async('contributor_portraits', kind, contributor_key, response, db, viewer)

@router.get('/contributors/person/{contributor_key}/availability', response_model_exclude_none=True)
async def person_tab_availability(contributor_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> ContributorAvailability:
    return await _invoke_async('person_tab_availability', contributor_key, response, db, viewer)

@router.get('/contributors/studio/{contributor_key}/availability', response_model_exclude_none=True)
async def studio_tab_availability(contributor_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> ContributorAvailability:
    return await _invoke_async('studio_tab_availability', contributor_key, response, db, viewer)

@router.get('/contributors/{kind}/{contributor_key}/availability', response_model_exclude_none=True)
async def contributor_domain_availability(kind: ContributorKind, contributor_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user_or_api_key)]) -> ContributorAvailability:
    return await _invoke_async('contributor_domain_availability', kind, contributor_key, response, db, viewer)

async def read_contributor_availability(kind, contributor_key, response, db, viewer):
    return await _invoke_async('read_contributor_availability', kind, contributor_key, response, db, viewer)

@router.get('/contributors/person/{contributor_key}/series/{series_id}/episode-credits')
async def contributor_episode_credits(contributor_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], series_id: Annotated[int, Path(ge=1, le=2147483647)], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user)], after_season: Annotated[int | None, Query(ge=0)]=None, local_only: bool=False) -> ContributorEpisodeCredits:
    return await _invoke_async('contributor_episode_credits', contributor_key, series_id, response, db, viewer, after_season, local_only)

@router.get('/contributors/{kind}/{contributor_key}')
async def contributor_details(kind: Literal['actor', 'staff', 'studio', 'person'], contributor_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], media_type: ContributorMediaScope='all', list_scope: ListScope='all', status: Literal['', 'watching', 'playing', 'played', 'completed', 'planning', 'paused', 'dropped']='', page: Annotated[int, Query(ge=1, le=500)]=1, cursor: Annotated[str | None, Query(max_length=400)]=None, source: Literal['', 'local', 'provider']='', role: PersonCreditRole | None=None, include_tab_snapshot: bool=False, defer_cold: bool=False, category_candidates: bool=False, membership_revision: Annotated[str | None, Query(pattern='^[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}:[01]$')]=None) -> ContributorPage:
    return await _invoke_async('contributor_details', kind, contributor_key, response, db, viewer, media_type, list_scope, status, page, cursor, source, role, include_tab_snapshot, defer_cold, category_candidates, membership_revision)

@router.get('/studios/{studio_key}')
async def studio_metadata(studio_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> StudioDetail:
    return await _invoke_async('studio_metadata', studio_key, db, viewer)

@router.get('/staff/{person_key}')
async def staff_metadata(person_key: Annotated[str, Path(pattern='^(catalogue|tmdb):[1-9][0-9]{0,9}$')], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> PersonDetail:
    return await _invoke_async('staff_metadata', person_key, db, viewer)

def encode_activity_cursor(created_at: datetime, row_id: int) -> str:
    return _invoke_sync('encode_activity_cursor', created_at, row_id)

def decode_activity_cursor(cursor: str) -> tuple[datetime, int]:
    return _invoke_sync('decode_activity_cursor', cursor)

@router.get('/profile/{username}/{media_type}')
@reader
async def profile_list(username: str, media_type: Literal['movie', 'series', 'all'], db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('profile_list', username, media_type, db, viewer)

@router.get('/home/panels')
@reader
async def home_panels(db: ScreenListDB, token: Annotated[str, Depends(oauth2_scheme)], response: Response, screen: bool=True, games: bool=True, sidebar: bool=False) -> dict:
    return await _invoke_async('home_panels', db, token, response, screen, games, sidebar)

@router.get('/home/progress')
@reader
async def home_progress(db: ScreenListDB, viewer: Annotated[User, Depends(get_current_user)], response: Response) -> dict:
    return await _invoke_async('home_progress', db, viewer, response)

@router.get('/home/activity')
@reader
async def home_activity(db: ScreenListDB, token: Annotated[str, Depends(oauth2_scheme)], response: Response, screen: bool=True, games: bool=True) -> dict:
    return await _invoke_async('home_activity', db, token, response, screen, games)

@router.get('/profile/{username}/{media_type}/list')
@reader
async def profile_list_page(username: str, media_type: ScreenListScope, db: ScreenListDB, viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks, status: TrackingStatus | None=None, sort: Literal['title', 'score', 'progress', 'updated']='title', q: Annotated[str, Query(max_length=200)]='', genre: Annotated[str, Query(max_length=200)]='', year: Annotated[str | None, Query(pattern='^\\d{4}$')]=None, favorites: bool=False, offset: Annotated[int, Query(ge=0)]=0, limit: Annotated[int, Query(ge=1, le=100)]=100, include_local_filters: bool=False, include_resident_list: bool=False):
    return await _invoke_async('profile_list_page', username, media_type, db, viewer, response, background_tasks, status, sort, q, genre, year, favorites, offset, limit, include_local_filters, include_resident_list)

@router.get('/profile/{username}/{media_type}/compare')
@reader
async def profile_list_compare(username: str, media_type: ScreenListScope, db: ScreenListDB, viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks, show_all: bool=False, sort: Literal['target', 'viewer']='target', status: str | None=None, q: str='', genre: str='', year: str | None=None, favorites: bool=False):
    return await _invoke_async('profile_list_compare', username, media_type, db, viewer, response, background_tasks, show_all, sort, status, q, genre, year, favorites)

@router.get('/profile/{username}/{media_type}/index')
@reader
async def profile_list_index(username: str, media_type: ScreenListScope, db: ScreenListDB, viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks):
    return await _invoke_async('profile_list_index', username, media_type, db, viewer, response, background_tasks)

@router.get('/profile/{username}/{media_type}/rows')
@reader
async def profile_list_rows(username: str, media_type: ScreenListScope, db: ScreenListDB, viewer: ScreenListViewer, response: Response, ids: Annotated[list[Annotated[int, Field(ge=-(1 << 52) + 1, le=2147483647)]], Query(min_length=1, max_length=100)]):
    return await _invoke_async('profile_list_rows', username, media_type, db, viewer, response, ids)

@router.get('/profile/{username}/series/{media_id}/seasons')
@reader
async def profile_series_seasons(username: str, media_id: Annotated[int, Path(gt=0, le=2147483647)], db: ScreenListDB, viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], response: Response):
    return await _invoke_async('profile_series_seasons', username, media_id, db, viewer, response)

@router.post('/stats/refresh')
async def refresh_my_statistics(response: Response, viewer: Annotated[User, Depends(get_current_user)]) -> StatisticsRefresh:
    return await _invoke_async('refresh_my_statistics', response, viewer)

@router.get('/stats/refresh')
async def my_statistics_refresh_status(response: Response, viewer: Annotated[User, Depends(get_current_user)]) -> StatisticsRefresh:
    return await _invoke_async('my_statistics_refresh_status', response, viewer)

@router.get('/profile/{username}/stats/overview')
@reader
async def profile_stats_overview(username: str, response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], media_type: Annotated[MediaScope, Query()]='all', section: Annotated[ScreenStatsSection | None, Query()]=None) -> OverviewResponse:
    return await _invoke_async('profile_stats_overview', username, response, db, viewer, media_type, section)

@router.get('/people/{username}/overview')
async def people_overview(username: str, response: Response, background: BackgroundTasks, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], show_screen: bool=True, show_games: bool=True) -> dict:
    return await _invoke_async('people_overview', username, response, background, db, viewer, show_screen, show_games)

@router.get('/profile/{username}/stats/overview-summary')
async def profile_overview_summary(username: str, response: Response, background: BackgroundTasks, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    return await _invoke_async('profile_overview_summary', username, response, background, db, viewer)

@router.get('/profile/{username}/stats/summary')
@reader
async def profile_stats(username: str, media_type: Literal['movie', 'series', 'all']='all', year: int | None=Query(None, ge=1900, le=2200), db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('profile_stats', username, media_type, year, db, viewer)

@router.post('/browse/context')
async def browse_context(body: BrowseContextRequest, response: Response, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user_or_api_key)):
    return await _invoke_async('browse_context', body, response, db, viewer)

@router.get('/browse/contributors/{kind}')
@reader
async def contributor_directory(kind: Literal['staff', 'studio'], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], scope: Literal['all', 'screen', 'movie', 'series', 'game']='all', sort: Literal['popular', 'birthdays', 'credits', 'name'] | None=None, page: Annotated[int, Query(ge=1, le=100)]=1, day: Annotated[str | None, Query(pattern='^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$')]=None, job: StaffJob | None=None, preview: bool=False) -> dict:
    return await _invoke_async('contributor_directory', kind, response, db, viewer, scope, sort, page, day, job, preview)

@router.get('/browse/facets')
@reader
async def browse_facets(response: Response, media_type: Literal['movie', 'series']='movie', region: str | None=Query(None, pattern='^[A-Z]{2}$'), genres: Annotated[str, Query(max_length=200)]='', db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('browse_facets', response, media_type, region, genres, db, viewer)

def browse_genres(value: str) -> list[int | str]:
    return _invoke_sync('browse_genres', value)

def browse_ids(value: str) -> list[int]:
    return _invoke_sync('browse_ids', value)

@router.get('/browse/sections')
@reader
async def browse_sections(response: Response, media_type: Literal['movie', 'series']='movie', region: str | None=Query(None, pattern='^[A-Z]{2}$'), min_score: Annotated[float, Query(ge=0, le=10)]=0, unfiltered: Annotated[bool, Query()]=False, stream: Annotated[bool, Query()]=False, db: AsyncSession=Depends(get_db, scope='request'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('browse_sections', response, media_type, region, min_score, unfiltered, stream, db, viewer)

@router.get('/browse')
@reader
async def browse(response: Response, request: Request, q: str=Query('', max_length=200), media_type: Literal['movie', 'series']='movie', page: int=Query(1, ge=1, le=500), genres: str=Query('', max_length=200), start: date | None=None, end: date | None=None, status: Literal['', 'airing', 'returning', 'finished', 'cancelled', 'upcoming', 'released']='', provider: int | None=Query(None, ge=1), region: str | None=Query(None, pattern='^[A-Z]{2}$'), sort: Literal['trending', 'popular', 'score', 'newest', 'oldest', 'upcoming', 'title']='popular', source: Literal['', 'local', 'remote']='', min_score: Annotated[float, Query(ge=0, le=10)]=0, cinema: Annotated[bool, Query()]=False, unfiltered: Annotated[bool, Query()]=False, include_returning: Annotated[bool, Query(include_in_schema=False)]=True, include_rereleases: Annotated[bool | None, Query()]=None, timeline: Annotated[bool, Query()]=False, with_facets: Annotated[bool, Query()]=False, cursor: Annotated[str | None, Query(max_length=160)]=None, window_target: Annotated[int | None, Query(ge=24, le=96)]=None, preview: bool=False, membership_revision: Annotated[str | None, Query(pattern='^[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}:[01]$')]=None, db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('browse', response, request, q, media_type, page, genres, start, end, status, provider, region, sort, source, min_score, cinema, unfiltered, include_returning, include_rereleases, timeline, with_facets, cursor, window_target, preview, membership_revision, db, viewer)

@router.get('/catalog')
async def catalog(q: str='', media_type: Literal['movie', 'series']='movie', region: str | None=Query(None, pattern='^[A-Z]{2}$'), unfiltered: Annotated[bool, Query()]=False, broaden: Annotated[bool, Query()]=False, scan_empty: Annotated[bool, Query()]=False, db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('catalog', q, media_type, region, unfiltered, broaden, scan_empty, db, viewer)

@router.get('/catalog/{media_type}/{tmdb_id}/preview')
async def catalog_preview(media_type: Literal['movie', 'series'], tmdb_id: Annotated[int, Path(gt=0, le=2147483647)], response: Response, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]):
    return await _invoke_async('catalog_preview', media_type, tmdb_id, response, db, viewer)

@router.post('/catalog/{media_type}/{tmdb_id}')
async def import_catalog_title(media_type: Literal['movie', 'series'], tmdb_id: Annotated[int, Path(gt=0, le=2147483647)], db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key)):
    return await _invoke_async('import_catalog_title', media_type, tmdb_id, db, viewer)

@router.get('/editor/{media_id}')
async def editor_context(media_id: int, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('editor_context', media_id, db, viewer)

@router.get('/title/{media_id}/seasons')
@reader
async def title_seasons(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], response: Response, background_tasks: BackgroundTasks, revision: Annotated[str | None, Query(max_length=80)]=None):
    return await _invoke_async('title_seasons', media_id, db, viewer, response, background_tasks, revision)

@router.get('/title/{media_id}/seasons-fragment')
@reader
async def title_seasons_fragment(media_id: Annotated[int, Path(gt=0, le=2147483647)], db: ScreenListDB, token: Annotated[str | None, Depends(oauth2_scheme_optional)], response: Response, background_tasks: BackgroundTasks, revision: Annotated[str | None, Query(max_length=80)]=None) -> dict:
    return await _invoke_async('title_seasons_fragment', media_id, db, token, response, background_tasks, revision)

async def _season_parent(db, media_id, *, prepared):
    return await _invoke_async('_season_parent', db, media_id, prepared=prepared)

async def read_title_seasons(db, media_id, viewer, background_tasks, revision, *, fragment=False):
    return await _invoke_async('read_title_seasons', db, media_id, viewer, background_tasks, revision, fragment=fragment)

@router.get('/title/{media_id}')
@reader
async def title(media_id: int, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User | None=Depends(get_optional_user_or_api_key), episodes: Annotated[bool, Query()]=True):
    return await _invoke_async('title', media_id, background_tasks, db, viewer, episodes)

@router.get('/title/{media_id}/related')
@reader
async def title_related(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('title_related', media_id, db, viewer)

@router.get('/title/{media_id}/episode-images')
@reader
async def title_episode_images(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    return await _invoke_async('title_episode_images', media_id, db, viewer)

@router.get('/title/{media_id}/social')
@reader
async def title_social(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('title_social', media_id, db, viewer)

@router.get('/title/{media_id}/people')
@reader
async def title_people(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)], characters: Annotated[bool, Query()]=False, background_tasks: BackgroundTasks=None) -> dict:
    return await _invoke_async('title_people', media_id, db, viewer, characters, background_tasks)

@router.get('/title/{media_id}/scores')
@reader
async def title_scores(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('title_scores', media_id, db, viewer)

@router.get('/title/{media_id}/background')
@reader
async def title_background(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    return await _invoke_async('title_background', media_id, db, viewer)

@router.get('/title/{media_id}/artwork-preview')
@reader
async def title_artwork_preview(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    return await _invoke_async('title_artwork_preview', media_id, db, viewer)

@router.get('/title/{media_id}/images')
@reader
async def title_images(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('title_images', media_id, db, viewer)

@router.post('/title/{media_id}/refresh-episodes')
async def refresh_episodes(media_id: int, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('refresh_episodes', media_id, db, viewer)

async def released_episodes(db, media):
    return await _invoke_async('released_episodes', db, media)

async def refresh_imminent_airtime_for_write(db, media, user_id):
    return await _invoke_async('refresh_imminent_airtime_for_write', db, media, user_id)

@router.patch('/entry/{media_id}/episode/{episode_id}')
async def save_episode_progress(media_id: Annotated[int, Path(gt=0)], episode_id: Annotated[int, Path(gt=0)], body: EpisodeProgressPatch, background_tasks: BackgroundTasks, db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _invoke_async('save_episode_progress', media_id, episode_id, body, background_tasks, db, viewer)

@router.patch('/entry/{media_id}/season/{season_number}')
async def save_season_progress(media_id: int, season_number: int, body: SeasonProgressPatch, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('save_season_progress', media_id, season_number, body, background_tasks, db, viewer)

@router.patch('/entry/{media_id}')
async def save_entry(media_id: int, body: EntryPatch, background_tasks: BackgroundTasks, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_current_user)):
    return await _invoke_async('save_entry', media_id, body, background_tasks, db, viewer)

async def _save_entry(media_id: int, body: EntryPatch, background_tasks: BackgroundTasks, db: AsyncSession, viewer: User, *, episode_change: tuple[int, bool] | None=None, preserve_status: bool=False, direct_episode: bool=False):
    return await _invoke_async('_save_entry', media_id, body, background_tasks, db, viewer, episode_change=episode_change, preserve_status=preserve_status, direct_episode=direct_episode)

@router.get('/delivery/{job_id}')
async def tracking_delivery_status(job_id: int, db: AsyncSession=Depends(get_db, scope='function'), viewer: User=Depends(get_tracking_write_user)):
    return await _invoke_async('tracking_delivery_status', job_id, db, viewer)

@router.get('/activity')
async def activity(db: Annotated[AsyncSession, Depends(get_db, scope='function')], viewer: Annotated[User, Depends(get_current_user)], cursor: str | None=None) -> dict:
    return await _invoke_async('activity', db, viewer, cursor)

_WRAPPER_NAMES = {'category_preferences','update_category_preferences','remove_entry','import_history','preferences','set_preferences','upcoming_seasons','group_outbound_delivery','notifications','recent_events','mark_events_seen','dismiss_event','provider_ignores','remove_provider_ignore','ignore_game_release_notifications','resolve_event','person_header','person_social','people_favorites','person','reorder_favorites','quick_search_local','quick_search_contributors','release_search_demand','people_search','follow_person','unfollow_person','library','get_library_state','update_library_state','retry_library_delivery','save_external_entry','contributor_portraits','person_tab_availability','studio_tab_availability','contributor_domain_availability','read_contributor_availability','contributor_episode_credits','contributor_details','studio_metadata','staff_metadata','encode_activity_cursor','decode_activity_cursor','profile_list','home_panels','home_progress','home_activity','profile_list_page','profile_list_compare','profile_list_index','profile_list_rows','profile_series_seasons','refresh_my_statistics','my_statistics_refresh_status','profile_stats_overview','people_overview','profile_overview_summary','profile_stats','browse_context','contributor_directory','browse_facets','browse_genres','browse_ids','browse_sections','browse','catalog','catalog_preview','import_catalog_title','editor_context','title_seasons','title_seasons_fragment','_season_parent','read_title_seasons','title','title_related','title_episode_images','title_social','title_people','title_scores','title_background','title_artwork_preview','title_images','refresh_episodes','released_episodes','refresh_imminent_airtime_for_write','save_episode_progress','save_season_progress','save_entry','_save_entry','tracking_delivery_status','activity'}

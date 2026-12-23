# app/models/__init__.py
from .game_mapping import GameMappingGeneration, GameMappingReference
from .base import Base, UserRole, MediaType, CollectionSource
from .users import User, UserSettings, TotpBackupCode
from .account_security import OidcIdentity, EmailChangeToken
from .connections import MediaServerConnection
from .steam import SteamConnection, SteamPlayerGame
from .scrobble_connection import ScrobbleConnection
from .profile import UserProfileData
from .comments import Comment
from .email_activation import EmailActivation
from .password_reset import PasswordResetToken
from .show import Show
from .seasons import SeriesSeason, SeasonTracking, SeasonReconcileJob
from .screen_appearances import ScreenActorAppearance
from .media import Media
from .collection import Collection, CollectionFile
from .events import WatchEvent
from .ratings import Rating
from .lists import List, ListItem
from .sync import SyncJob, SyncStatus
from .library_selections import JellyfinLibrarySelection, EmbyLibrarySelection, PlexLibrarySelection
from .playback_session import PlaybackSession
from .playback_progress import PlaybackProgress
from .follows import Follow
from .global_settings import GlobalSettings
from .season_override import ShowSeasonOverride
from .media_request import MediaRequest
from .image_cache import ImageCache
from .media_translation import MediaTranslation
from .show_translation import ShowTranslation
from .episode_order import EpisodeOrderMapping, UserShowEpisodeOrder, ShowEpisodePosition
from .rewatch import ShowRewatch, RewatchProgress
from .title_credits import TitleCredits
from .calendar_cache import UserCalendarCache
from .plex_pending_push import PlexPendingPush
from .oauth_device import OAuthDeviceGrant
from .tracking import FavoriteSync, MediaFavorite, TrackedEntry, TrackingActivity, TrackingDeliveryJob, TrackingDeletion, TrackingPreferences, TrackingSeasonReleaseObservation, SyncReview, StreamBaseline, CloudBaseline, ProviderIgnore, ProviderMatch, StreamAction, CloudAction, WebPushSubscription
from .streaming_library import StreamingLibraryIntent, StreamingLibraryDelivery
from .netflix_import import NetflixImportSession
from .watch_intent import WatchIntent
from .statistics import StatsMetadataRevision, UserStatsSnapshot, UserStatsState
from .game_statistics import GameStatsState
from .games import (GameEntry, GameChildState, GameFavorite, GameAchievement, GameAchievementUnlock, GameActivity,
                    GameReleaseNotificationObservation, GameReleaseNotificationIgnore)
from .catalogue import (CatalogueEntity, CatalogueIdentity, CatalogueLegacyLink, CatalogueShowLink,
                        BookEdition, GameRelease, CatalogueCredit, ScreenCharacter, CharacterAppearance,
                        CharacterPerformance, CatalogueRelationship, MetadataSnapshot,
                        MetadataProviderBudget, SteamPriceSnapshot)

from .timestamps import configure_millisecond_timestamps
configure_millisecond_timestamps(Base)

from .game_runner import GameWorkDemand, GameProviderTicket, GameProviderTurn, GameMapperState, GameMapperItem, GameMapperInterest, GameMapperEdge
from .search_demand import SearchDemand

__all__ = [
    'GameMappingGeneration', 'GameMappingReference', 'SteamPlayerGame', 'SeriesSeason', 'SeasonTracking', 'SeasonReconcileJob', 'GameWorkDemand', 'GameProviderTicket', 'GameProviderTurn', 'GameMapperState', 'GameMapperItem', 'GameMapperInterest', 'GameMapperEdge', 'SearchDemand',
    "Base",
    "UserRole", "MediaType", "CollectionSource",
    "User", "UserSettings", "TotpBackupCode", "OidcIdentity", "EmailChangeToken",
    "MediaServerConnection",
    "ScrobbleConnection",
    "UserProfileData",
    "Comment",
    "EmailActivation",
    "PasswordResetToken",
    "Show",
    "ScreenActorAppearance",
    "Media",
    "Collection", "CollectionFile",
    "WatchEvent",
    "Rating",
    "List", "ListItem",
    "SyncJob", "SyncStatus",
    "JellyfinLibrarySelection", "EmbyLibrarySelection", "PlexLibrarySelection",
    "PlaybackSession",
    "PlaybackProgress",
    "Follow",
    "GlobalSettings",
    "ShowSeasonOverride",
    "MediaRequest",
    "ImageCache",
    "MediaTranslation",
    "ShowTranslation",
    "EpisodeOrderMapping", "UserShowEpisodeOrder", "ShowEpisodePosition",
    "ShowRewatch", "RewatchProgress",
    "PlexPendingPush",
    "OAuthDeviceGrant",
    "CloudBaseline",
    "ProviderIgnore",
    "ProviderMatch",
    "StreamAction",
    "CloudAction",
    "WebPushSubscription",
    "TrackingDeliveryJob",
    "TrackingSeasonReleaseObservation",
    "StreamingLibraryIntent", "StreamingLibraryDelivery",
    "NetflixImportSession",
    "WatchIntent",
    "TitleCredits", "UserCalendarCache",
    "FavoriteSync", "MediaFavorite", "TrackedEntry", "TrackingActivity", "TrackingDeletion", "TrackingPreferences",
    "SyncReview", "StreamBaseline",
    "CatalogueEntity", "CatalogueIdentity", "CatalogueLegacyLink", "CatalogueShowLink",
    "BookEdition", "GameRelease", "CatalogueCredit", "ScreenCharacter", "CharacterAppearance",
    "CharacterPerformance", "CatalogueRelationship", "MetadataSnapshot",
    "MetadataProviderBudget", "SteamPriceSnapshot",
    "StatsMetadataRevision", "UserStatsSnapshot", "UserStatsState",
    "GameStatsState",
    "GameEntry", "GameChildState", "GameFavorite", "GameAchievement", "GameAchievementUnlock", "GameActivity",
    "GameReleaseNotificationObservation", "GameReleaseNotificationIgnore", "SteamConnection",
]

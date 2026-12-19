from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Integer, String, func, Index, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class MediaServerConnection(Base):
    __tablename__ = "media_server_connections"
    __table_args__ = (
        CheckConstraint("type IN ('plex','jellyfin','emby','nuvio','stremio','arvio','steam')", name='ck_msc_type'),
        Index(
            "uq_msc_user_stremio_account",
            "user_id", "provider_account_id", unique=True,
            postgresql_where=text("type = 'stremio' AND provider_account_id IS NOT NULL"),
            sqlite_where=text("type = 'stremio' AND provider_account_id IS NOT NULL"),
        ),
        Index(
            "uq_msc_user_nuvio_identity",
            "user_id", "url", "provider_account_id", "server_user_id", unique=True,
            postgresql_where=text("type = 'nuvio' AND provider_account_id IS NOT NULL AND server_user_id IS NOT NULL"),
            sqlite_where=text("type = 'nuvio' AND provider_account_id IS NOT NULL AND server_user_id IS NOT NULL"),
        ),
    )

    id               : Mapped[int]           = mapped_column(Integer, primary_key=True)
    user_id          : Mapped[int]           = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    type             : Mapped[str]           = mapped_column(String(50), nullable=False)   # plex | jellyfin | emby | nuvio | stremio | arvio | steam
    name             : Mapped[str]           = mapped_column(String(255), nullable=False)
    url              : Mapped[str]           = mapped_column(String(500), nullable=False)
    token            : Mapped[str]           = mapped_column(String(500), nullable=False)
    server_user_id   : Mapped[Optional[str]] = mapped_column(String(255))  # jellyfin/emby user ID
    # Stable account identity returned by the provider's authenticated session.
    provider_account_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Incremented when the account/profile attached to this row changes. Workers
    # capture it before network I/O and verify it before using the result.
    identity_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # A provider call may finish before its bookkeeping is committed. Fence
    # those ORM updates too, so an old identity cannot overwrite a later reset.
    __mapper_args__ = {"version_id_col": identity_version, "version_id_generator": False}
    server_username  : Mapped[Optional[str]] = mapped_column(String(255))  # plex username for webhook attribution

    # Plex "Login with Plex" (PIN auth). NULL on manually-configured connections.
    # plex_auth_token is the account-level token (needed for watchlist / Discover /
    # community calls, which a scoped per-server token can't make); token stays the
    # per-server token used for library reads and scrobbling.
    plex_auth_token         : Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    plex_account_id         : Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    plex_machine_identifier : Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # Inbound sync flags (source → Scrob)
    sync_collection  : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    sync_watched     : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    sync_ratings     : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    sync_favorites   : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    sync_playback    : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    # Existing connections keep their selection semantics; new media servers
    # wait for the library picker to be saved before any pull can include them.
    libraries_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    # Outbound push flags (Scrob → source)
    push_watched     : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    push_collection  : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    push_playback    : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    push_ratings     : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    push_favorites   : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Auto sync interval in hours (null = disabled)
    auto_sync_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    auto_push_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Plex watchlist → Radarr/Sonarr auto-request (Plex connections only)
    watchlist_to_radarr       : Mapped[bool]           = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    watchlist_to_sonarr       : Mapped[bool]           = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    watchlist_all_users       : Mapped[bool]           = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    watchlist_monitored_users : Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    watchlist_synced_ids      : Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Stremio account datastore sync state
    stremio_pull_cursor_at     : Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    stremio_full_sync_done     : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # IDs successfully managed by AnyList on a Stremio/Nuvio connection.
    # The legacy column name is retained for migration compatibility.
    stremio_pushed_library_ids : Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Plex watchlist ↔ Scrob list sync (Plex connections only)
    plex_sync_watchlist : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    plex_push_watchlist : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Typed keys ("movie:603") on the Plex watchlist as of the last successful
    # reconcile; NULL = never reconciled, so deletions are never inferred.
    # Unrelated to watchlist_synced_ids above (the Radarr/Sonarr request cache).
    plex_watchlist_synced_keys : Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Plex per-play watch history backfill cursor (Plex connections only)
    plex_history_cursor_at : Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    created_at       : Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)

    @property
    def plex_account_token(self) -> str:
        """Token for account-scoped Plex calls (watchlist, Discover, community).

        Uses the account-level token from "Login with Plex" when present, else
        falls back to the stored server token (correct for owner-token setups)."""
        return self.plex_auth_token or self.token

    @property
    def push_enabled(self) -> bool:
        """Whether this connection has any Scrob → server push direction enabled.

        Single source of truth for the auto-push scheduler and the manual push
        endpoint, so a newly added push flag can't be forgotten in one of them
        again (plex_push_watchlist was, leaving watchlist-only connections
        without auto-push)."""
        return bool(
            self.push_collection
            or self.push_watched
            or self.push_playback
            or self.push_ratings
            or self.push_favorites
            or self.plex_push_watchlist
        )

    @property
    def scheduled_auto_push_interval(self) -> Optional[float]:
        """Interval for scheduled full pushes, when this provider supports them.

        Nuvio and Stremio receive targeted updates as local changes happen, so
        periodic full pushes are redundant work. Keep the stored field for
        compatibility, but never schedule those full pushes automatically.
        """
        if self.type in {"nuvio", "stremio"}:
            return None
        return self.auto_push_interval

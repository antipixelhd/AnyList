from pathlib import Path
from typing import Literal, Optional
from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database — accept either a full URL or individual components
    database_url: Optional[str] = None
    postgres_user: Optional[str] = None
    postgres_password: Optional[str] = None
    postgres_db: Optional[str] = None
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    database_pool_size: int = Field(default=20, ge=1)
    database_pool_overflow: int = Field(default=10, ge=0)
    database_reader_pool_size: Optional[int] = Field(default=None, ge=1)
    database_reader_pool_overflow: Optional[int] = Field(default=None, ge=0)

    def effective_database_pool(self, *, role: str = "primary", reader_count: int | None = None) -> tuple[int, int]:
        """Return ``(pool_size, max_overflow)`` sized safely across primary and read workers."""
        if role == "reader":
            workers = max(1, reader_count if reader_count is not None else (self.api_read_workers or 1))
            size = (
                self.database_reader_pool_size
                if self.database_reader_pool_size is not None
                else max(4, min(8, self.database_pool_size // workers))
            )
            overflow = (
                self.database_reader_pool_overflow
                if self.database_reader_pool_overflow is not None
                else max(2, min(4, self.database_pool_overflow // workers))
            )
            return size, overflow
        return self.database_pool_size, self.database_pool_overflow

    secret_key: str
    # Required only for the unauthenticated first-run backup restore flow.
    # Keep unset to disable bootstrap restore entirely.
    bootstrap_restore_token: Optional[str] = Field(default=None, repr=False)

    server_url: str = "http://localhost:7330"

    # Intentionally public operator disclosures, supplied privately at runtime.
    legal_pages_enabled: bool = False
    legal_operator_name: str = ""
    legal_operator_address: str = ""
    legal_contact_email: str = ""
    legal_privacy_email: str = ""
    legal_hosting_details: str = ""
    legal_retention_details: str = ""
    legal_transfer_details: str = ""

    # Already set to UTC in the Dockerfiles (ENV TZ=UTC) for the container's own
    # system clock; reused here as the server-side "today" for pages that have
    # no per-request browser timezone to go on (e.g. /airing-today's plain SSR
    # fetch, unlike the homepage widget which fetches client-side and can send
    # the visitor's real one).
    tz: str = "UTC"

    # Set at image build time (see Dockerfile / release workflow) to the actual
    # release version; falls back to "dev" for local/non-release builds.
    app_version: str = "dev"

    # OIDC / SSO
    oidc_enabled: bool = False
    oidc_issuer_url: Optional[str] = None
    oidc_provider_name: str = "SSO"
    oidc_client_id: Optional[str] = None
    oidc_client_secret: Optional[str] = None
    oidc_auth_url: Optional[str] = None
    oidc_token_url: Optional[str] = None
    oidc_userinfo_url: Optional[str] = None
    # OIDC_REDIRECT_URL must point to the frontend /oidc-callback page
    oidc_redirect_url: str = "http://localhost:7330/oidc-callback"
    oidc_logout_url: Optional[str] = None
    oidc_identifier_field: str = "email"
    oidc_scopes: str = "openid email profile"
    oidc_auto_create_users: bool = False
    oidc_require_verified_email: bool = False
    oidc_disable_password_login: bool = False

    enable_registrations: bool = False
    new_accounts_games_access: bool = False
    game_background_mapper_enabled: bool = True
    game_background_imdb_person_enabled: bool = False
    catalogue_worker_mode: Literal["embedded", "external"] = "embedded"
    api_read_workers: int = Field(default=0, ge=0, le=8)
    # Shared soft RAM budget (MiB) across in-process compressed caches, RAM-resident
    # read models, local search caching, and low-churn priority warming.
    # 0 = legacy conservative defaults (optional RAM tiers stay disabled).
    anylist_ram_budget_mb: int = Field(default=0, ge=0, le=32768)
    anylist_ram_wiggle_ratio: float = Field(default=1.20, ge=1.0, le=2.0)
    anylist_ram_warn_ratio: float = Field(default=0.85, ge=0.5, le=1.0)
    anylist_ram_warmer_enabled: Optional[bool] = None
    anylist_rebuild_debounce_seconds: Optional[float] = Field(default=None, ge=0.0, le=30.0)
    postgres_ram_budget_mb: int = Field(default=0, ge=0, le=65536)
    local_igdb_available: bool = False
    local_screen_search_enabled: bool = False
    local_contributor_search_enabled: bool = False
    imdb_title_credit_access_revision: int = Field(default=1, ge=1)
    sync_concurrency: int = Field(default=1, ge=1, le=8)
    registration_max_allowed_users: int = 0

    # Server defaults survive database resets; account/global DB overrides win.
    tmdb_api_key: Optional[str] = Field(default=None, repr=False)
    tvdb_api_key: Optional[str] = Field(default=None, repr=False)
    tvdb_subscriber_pin: Optional[str] = Field(default=None, repr=False)
    igdb_client_id: Optional[str] = Field(default=None, repr=False)
    igdb_client_secret: Optional[str] = Field(default=None, repr=False)
    hardcover_api_key: Optional[str] = Field(default=None, repr=False)
    rawg_api_key: Optional[str] = Field(default=None, repr=False)
    itad_api_key: Optional[str] = Field(default=None, repr=False)
    steam_web_api_key: Optional[str] = Field(default=None, repr=False)
    steamgriddb_api_key: Optional[str] = Field(default=None, repr=False)
    steam_daily_budget: int = Field(default=90000, ge=0, le=100000)
    # Local safety budget; the provider account's plan is still authoritative.
    rawg_monthly_budget: int = Field(default=19000, ge=0, le=20000)
    hardcover_daily_budget: int = Field(default=5000, ge=0, le=5000)
    openlibrary_contact_email: str = Field(
        default="",
        pattern=r"^$|^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$",
        repr=False,
    )
    # Public MDBList catalogues used by Browse's IMDb rating/vote rankings.
    mdblist_browse_movie_list_id: int = Field(default=64016, gt=0)
    mdblist_browse_series_list_id: int = Field(default=177610, gt=0)

    # Trakt.tv
    trakt_client_id: Optional[str] = None
    trakt_client_secret: Optional[str] = None

    require_email_validation: bool = False
    smtp_address: Optional[str] = None
    smtp_port: int = 587
    smtp_encryption: str = "tls"
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    from_email: Optional[str] = None

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        if not all([self.postgres_user, self.postgres_password, self.postgres_db]):
            raise ValueError(
                "Either DATABASE_URL or POSTGRES_USER / POSTGRES_PASSWORD / POSTGRES_DB must be set"
            )
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    # File storage root — override with DATA_DIR env var in production / Docker
    data_dir: Path = Path(__file__).parent.parent / "data"
    tmdb_daily_export_path: Optional[Path] = None

    model_config = {
        "env_file": (
            Path(__file__).parent.parent.parent / ".env.providers",
            Path(__file__).parent.parent.parent / ".env",
        ),
        "env_file_encoding": "utf-8",
        "extra": "ignore",
        "hide_input_in_errors": True,
    }


settings = Settings()

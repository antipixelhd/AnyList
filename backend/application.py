"""Compose the API without creating an application when imported by workers."""

from contextlib import asynccontextmanager
import asyncio
import logging
import os
from pathlib import Path
import time

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncSession

import models  # noqa: F401 - register all model tables before startup
from core import netflix_sessions, scheduler
from core.access_log import install as install_access_log_redaction
from core.api_roles import ApiRole, ReaderRoutes
from core.config import settings
from core.fast_json import FastJSONResponse
from core.http_cache import ConditionalETagMiddleware
from core.headroom import HeadroomMiddleware
from core.game_work import GameWorkMiddleware
from core.observability import configure as configure_observability
from core.observability import install_middleware as install_observability_middleware
from core.observability import shutdown as shutdown_observability
from core.limiter import GlobalRateLimitMiddleware, limiter
from core.read_workers import ReadOnlyApp, ReadWorkerMiddleware, read_workers
from core.sequence_health import REPAIR_PRIMARY_KEYS
from db import Base, async_sessionmaker, engine
from dependencies import require_admin
from models.playback_session import PlaybackSession
from models.sync import SyncJob, SyncStatus
from models.users import User
from routers import (
    admin,
    admin_health,
    admin_pipelines,
    admin_data_health,
    admin_identity_conflicts,
    auth,
    bingebase,
    calendar,
    catalogue,
    comments,
    compat,
    export,
    games,
    history,
    legal,
    lists,
    mdblist,
    media,
    media_discovery,
    media_playback,
    netflix_import,
    oidc,
    profile,
    push,
    ratings,
    season_tracking,
    sharing,
    shows,
    simkl,
    steam,
    sync,
    tracking,
    trakt,
    webhooks,
    yamtrack,
)

install_access_log_redaction()
log = logging.getLogger(__name__)


async def initialize_primary():
    # Keep fresh-database boot compatibility. Housekeeping is scheduled after
    # lifespan readiness so health can bind without waiting on old-job cleanup.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
        await conn.exec_driver_sql(REPAIR_PRIMARY_KEYS)


async def post_boot_housekeeping():
    try:
        await netflix_sessions.cleanup_expired_netflix_imports()
        async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with async_session() as db:
            await db.execute(
                update(SyncJob)
                .where(SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]))
                .values(status=SyncStatus.failed, error_message="Aborted due to server restart")
            )
            await db.execute(delete(PlaybackSession))
            await db.commit()
        await netflix_sessions.resume_incomplete_netflix_imports()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Post-boot housekeeping failed")


CONTROL = Path("/run/anylist")


@asynccontextmanager
async def primary_services(app, recover):
    started = time.monotonic()
    if recover:
        await initialize_primary()
        print(f"ANYLIST_STARTUP phase=database_init seconds={time.monotonic()-started:.3f}", flush=True)
    async with scheduler.background_jobs(), read_workers(app, settings.api_read_workers):
        # A warm promotion must preserve live playback and in-flight sync state.
        housekeeping = asyncio.create_task(post_boot_housekeeping()) if recover else None
        print(f"ANYLIST_STARTUP phase=workers_ready seconds={time.monotonic()-started:.3f}", flush=True)
        app.state.worker_owner = True
        try:
            yield
        finally:
            app.state.worker_owner = False
            if housekeeping:
                housekeeping.cancel()
                await asyncio.gather(housekeeping, return_exceptions=True)


async def follow_slot(app, slot, ready=None):
    import fcntl

    def selected():
        return (CONTROL / "active").read_text().strip() == slot

    cold = selected() and not (CONTROL / "handover").exists()
    if ready and not cold:
        ready.set()
    while True:
        try:
            if selected():
                # This inode is provisioned once and never replaced. Linux flock
                # is released on process death, even after an ungraceful exit.
                with (CONTROL / "workers.lock").open("rb") as lease:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        if selected():
                            async with primary_services(app, cold):
                                if ready:
                                    ready.set()
                                cold = False
                                while selected():
                                    await asyncio.sleep(.25)
            else:
                if ready:
                    ready.set()
                cold = False
        except Exception:
            log.exception("Worker ownership failed, retrying")
            await asyncio.sleep(2)
        await asyncio.sleep(.25)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from core.instance_metrics import metrics
    from core.fast_json import CODEC_INFO
    from db import POOL_OVERFLOW, POOL_SIZE

    started = time.monotonic()
    app.state.worker_owner = False
    loop_name = type(asyncio.get_running_loop()).__module__
    print(
        f"ANYLIST_RUNTIME role={app.state.role.value} loop={loop_name} "
        f"json_loads={CODEC_INFO['json_loads']} compression={CODEC_INFO['compression']} "
        f"read_workers={settings.api_read_workers} db_pool={POOL_SIZE}+{POOL_OVERFLOW}",
        flush=True,
    )
    sampler = asyncio.create_task(metrics.run()) if app.state.role == ApiRole.PRIMARY else None
    otel_poller = None
    if app.state.role == ApiRole.PRIMARY and getattr(getattr(app.state, "observability", None), "enabled", False):
        from core.otel_metrics import operational_state
        otel_poller = asyncio.create_task(operational_state.run())
    try:
        slot = os.getenv("ANYLIST_SLOT")
        if app.state.role != ApiRole.PRIMARY:
            from core import read_model_ram
            inval_task = asyncio.create_task(read_model_ram.listen_loop()) if read_model_ram.enabled() else None
            try:
                yield
            finally:
                if inval_task is not None:
                    inval_task.cancel()
                    await asyncio.gather(inval_task, return_exceptions=True)
        elif slot:
            if slot not in ("blue", "green") or (CONTROL / "active").read_text().strip() not in ("blue", "green"):
                raise RuntimeError("Invalid production slot configuration")
            ready = asyncio.Event()
            watcher = asyncio.create_task(follow_slot(app, slot, ready))
            try:
                # A cold primary must finish initialization before accepting requests.
                await asyncio.wait_for(ready.wait(), timeout=150)
                print(f"ANYLIST_STARTUP phase=slot_ready slot={slot} seconds={time.monotonic()-started:.3f}", flush=True)
                yield
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        else:
            async with primary_services(app, True):
                print(f"ANYLIST_STARTUP phase=primary_ready seconds={time.monotonic()-started:.3f}", flush=True)
                yield
    finally:
        if otel_poller:
            otel_poller.cancel()
            await asyncio.gather(otel_poller, return_exceptions=True)
        if sampler:
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
            await admin_health.dashboard.close()
        try:
            await close_clients()
        finally:
            shutdown_observability()


async def close_clients():
    from core import (
        chronological_discovery,
        game_metadata,
        mdblist,
        tmdb,
        tracking_episode_loading,
        tvdb,
    )

    await game_metadata.close(engine)
    await tracking_episode_loading.close()
    await chronological_discovery.close()
    await tmdb.close()
    await tvdb.close()
    await mdblist.close()
    await media.close_rpdb_client()

    await engine.dispose()


def create_app(*, role: ApiRole | str = ApiRole.PRIMARY) -> FastAPI:
    # Rate limiter — keyed by client IP, in-memory storage (suitable for single-instance deploy).
    # API docs (docs_url/redoc_url/openapi_url) are disabled here and re-added below behind
    # require_admin — the schema reveals the full endpoint surface and exact app version,
    # which shouldn't be public on a self-hosted instance that may be internet-facing.
    app = FastAPI(
        title="AnyList",
        version=settings.app_version,
        lifespan=lifespan,
        default_response_class=FastJSONResponse,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.role = ApiRole(role)
    observability = configure_observability()
    app.state.observability = observability
    install_observability_middleware(app, observability)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    if app.state.role == ApiRole.PRIMARY:
        app.add_middleware(GlobalRateLimitMiddleware)
    app.add_middleware(HeadroomMiddleware)
    app.add_middleware(GameWorkMiddleware)
    app.add_middleware(ConditionalETagMiddleware)
    if app.state.role == ApiRole.PRIMARY:
        app.add_middleware(ReadWorkerMiddleware)
    else:
        app.add_middleware(ReadOnlyApp)

    @app.get("/openapi.json", include_in_schema=False)
    async def get_openapi_schema(_: User = Depends(require_admin)):
        return JSONResponse(app.openapi())

    @app.get("/docs", include_in_schema=False)
    async def get_docs(_: User = Depends(require_admin)):
        return get_swagger_ui_html(
            openapi_url="/openapi.json", title=f"{app.title} - Swagger UI"
        )

    @app.get("/redoc", include_in_schema=False)
    async def get_redoc(_: User = Depends(require_admin)):
        return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")

    # The backend is internal-only (localhost), but lock CORS to the configured
    # frontend origin as defence-in-depth. The backend uses Bearer token auth only
    # (no cookies), so allow_credentials is not needed. Internal read workers sit
    # behind the primary's middleware and do not need a second CORS wrapper.
    if app.state.role == ApiRole.PRIMARY:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[settings.server_url],
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(season_tracking.router)
    app.include_router(catalogue.router)
    app.include_router(games.router)
    app.include_router(tracking.router, prefix="/tracking", tags=["tracking"])
    app.include_router(auth.router, prefix="/auth", tags=["auth"])
    app.include_router(oidc.router, prefix="/auth/oidc", tags=["oidc"])
    app.include_router(webhooks.router, prefix="/webhooks", tags=["webhooks"])
    app.include_router(media_discovery.router, prefix="/media", tags=["media"])
    app.include_router(media_playback.router, prefix="/media", tags=["media"])
    app.include_router(media.router, prefix="/media", tags=["media"])
    app.include_router(history.router, prefix="/history", tags=["history"])
    app.include_router(ratings.router, prefix="/ratings", tags=["ratings"])
    app.include_router(push.router, prefix="/push", tags=["push"])
    app.include_router(sync.router, prefix="/sync", tags=["sync"])
    app.include_router(shows.router, prefix="/shows", tags=["shows"])
    app.include_router(lists.router, prefix="/lists", tags=["lists"])
    app.include_router(profile.router, prefix="/profile", tags=["profile"])
    app.include_router(sharing.router)
    app.include_router(legal.router)
    app.include_router(steam.router)
    app.include_router(trakt.router, prefix="/trakt", tags=["trakt"])
    app.include_router(simkl.router, prefix="/simkl", tags=["simkl"])
    app.include_router(mdblist.router, prefix="/mdblist", tags=["mdblist"])
    app.include_router(bingebase.router, prefix="/bingebase", tags=["bingebase"])
    app.include_router(comments.router, prefix="/comments", tags=["comments"])
    app.include_router(admin.router, prefix="/admin", tags=["admin"])
    app.include_router(admin_health.router)
    app.include_router(admin_pipelines.router)
    app.include_router(admin_data_health.router)
    app.include_router(admin_identity_conflicts.router)
    app.include_router(export.router, prefix="/export", tags=["export"])
    app.include_router(yamtrack.router, prefix="/yamtrack", tags=["yamtrack"])
    app.include_router(netflix_import.router, prefix="/imports", tags=["imports"])
    app.include_router(calendar.router, prefix="/calendar", tags=["calendar"])
    app.include_router(compat.router, tags=["compat"])

    @app.get("/health")
    async def health(workers: bool = False):
        if workers and not getattr(app.state, "worker_owner", False):
            return JSONResponse(status_code=503, content={"status": "standby"})
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse(
                status_code=503, content={"status": "error", "app": "AnyList"}
            )
        return {"status": "ok", "app": "AnyList"}

    app.state.reader_routes = ReaderRoutes(app.routes)
    return app

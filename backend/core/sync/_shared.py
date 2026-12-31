# ruff: noqa: F401,F821
"""Shared synchronization primitives.

This module is an implementation home. Public imports remain available from the
legacy facade for compatibility with routers, jobs, and test patch targets.
"""

"""Media server synchronization, collection delivery, and repair jobs."""

import asyncio
import json
import logging
import re
from core.sync_reconciliation import add_watch_event
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Literal

from dateutil import parser
from sqlalchemy import cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import (
    arvio,
    arvio_payloads,
    db_queries,
    emby,
    jellyfin,
    nuvio,
    nuvio_payloads,
    nuvio_projection,
    outbound_sync,
    plex,
    plex_watchlist,
    settings_store,
    show_metadata,
    stremio,
    stremio_delivery,
    stremio_payloads,
    tmdb,
    watch_echo,
)
from core.catalog_import import get_or_create_series_media
from core.connection_identity import refresh_stream_connection
from core.config import settings
from core.sync_admission import SyncAdmission
from core.sync_collection import CollectionMembershipBatch
from core.sync_collection import collection_added_at_heal_stmt as collection_added_at_heal_stmt
from core.db_queries import select_in_chunks as _select_in_chunks
from core.enrichment import (
    apply_media_change_safely,
    create_media_safely,
    enrich_episode_from_tvdb,
    enrich_media,
    enrich_media_safely,
    enrich_series_from_show,
    is_unmapped_tvdb_episode,
)
from core.episode_order import load_tvdb_episode_id_positions, reconcile_divergent_episode_media
from core.identity import coerce_id
from core.image_cache import pre_cache_all_collected_bg
from core.jellyfin import get_jellyfin_tmdb_id
from core.rewatch import get_active_rewatches_for_shows, record_rewatch_progress
from core.sync_jobs import (
    SyncCancelled,
    mark_job_running_unless_cancelled,
    raise_if_cancelled,
)
from core.translations import get_user_metadata_language
from core.watch_dedup import (
    find_duplicate_watch_event,
    get_dedup_window_minutes,
    is_duplicate_watch_time,
)
from db import engine
from models.base import CollectionSource, MediaType
from models.collection import Collection, CollectionFile
from models.connections import MediaServerConnection
from models.events import WatchEvent
from models.library_selections import (
    EmbyLibrarySelection,
    JellyfinLibrarySelection,
    PlexLibrarySelection,
)
from models.media import Media
from models.playback_progress import PlaybackProgress
from models.plex_pending_push import PlexPendingPush
from models.ratings import Rating, RatingChanges, RatingKey
from models.rewatch import RewatchProgress, ShowRewatch
from models.show import Show
from models.sync import SyncJob, SyncStatus
from models.users import UserSettings

logger = logging.getLogger("uvicorn.error")



from . import _shared

# Make the shared dependency namespace available while definitions load.
globals().update({k: v for k, v in vars(_shared).items() if not k.startswith("__")})

async def _record_full_push_visibility_echo(db, conn, written) -> None:
    """Persist a confirmed settings echo before later full-push writes run."""
    from core.nuvio_visibility import record_visibility_echo
    await record_visibility_echo(db, conn, written)
    await db.commit()


_sync_admission = SyncAdmission(settings.sync_concurrency)


BATCH_SIZE = 500


TMDB_CONCURRENCY = 5


_MAX_IN_PARAMS = 30_000


_MEDIA_BROWSER_ITEM_SOURCES = (
    CollectionSource.jellyfin,
    CollectionSource.emby,
    CollectionSource.nuvio,
    CollectionSource.stremio,
    CollectionSource.arvio,
)


def extract_watch_state(item: dict, source: CollectionSource) -> dict:
    state = {"completed": False, "last_played": None, "play_count": 0, "user_rating": None}

    if source in _MEDIA_BROWSER_ITEM_SOURCES:
        user_data = item.get("UserData", {})
        state["completed"] = user_data.get("Played", False)
        state["play_count"] = user_data.get("PlayCount", 1 if state["completed"] else 0)
        lp = user_data.get("LastPlayedDate")
        if lp:
            dt = parser.isoparse(lp)
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            state["last_played"] = dt
        r = user_data.get("Rating")
        if r is not None:
            state["user_rating"] = float(r)
    else:  # Plex
        state["play_count"] = int(item.get("viewCount", 0))
        state["completed"] = state["play_count"] > 0
        lp = item.get("lastViewedAt")
        if lp:
            state["last_played"] = datetime.fromtimestamp(lp, tz=timezone.utc).replace(tzinfo=None)
        r = item.get("userRating")
        if r is not None:
            state["user_rating"] = float(r)

    return state


def provider_added_at(item: dict, source: CollectionSource) -> datetime | None:
    """When the media server added this item to its library, as naive UTC.

    Returns None when the source has no such concept or the value is missing
    or unparseable, in which case the caller leaves the column on its server
    default. Sources are matched explicitly rather than through
    _MEDIA_BROWSER_ITEM_SOURCES: Nuvio and Stremio items are synthesized with
    a fixed key set and carry no date, and matching them here would only wait
    for a key rename to start feeding in something wrong."""
    if source is CollectionSource.plex:
        raw = item.get("addedAt")
        if raw is None:
            return None
        try:
            return datetime.fromtimestamp(int(raw), tz=timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    if source in (CollectionSource.jellyfin, CollectionSource.emby, CollectionSource.arvio):
        raw = item.get("DateCreated")
        if not raw:
            return None
        try:
            dt = parser.isoparse(raw)
        except (TypeError, ValueError):
            return None
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt

    return None


def is_fresh_rewatch_play(
    already_recorded: bool,
    media_type: MediaType,
    show_id: int | None,
    media_id: int,
    active_rewatches_by_show_id: dict,
    rewatch_progressed_media_ids: set,
    last_played,
) -> bool:
    """A full-library sync must not skip an episode just because it already
    has watch history - that's true of almost every rewatch by definition.
    But it also can't treat every "watched" flag as a fresh play, since
    Plex/Jellyfin/Emby's played flag stays true forever once set - so this
    only counts a play as belonging to the active rewatch if it hasn't been
    counted for that cycle yet AND the server's own last-played date is on
    or after the rewatch's start."""
    if not already_recorded or media_type != MediaType.episode or show_id is None:
        return False
    active_rewatch = active_rewatches_by_show_id.get(show_id)
    return bool(
        active_rewatch
        and media_id not in rewatch_progressed_media_ids
        and last_played
        and last_played >= active_rewatch.started_at
    )


def extract_jellyfin_quality(item: dict) -> dict:
    from core.jellyfin import extract_quality
    quality = extract_quality(item.get("MediaStreams", []))
    quality["file_path"] = item.get("Path")
    return quality


async def sync_shows_batch(
    series_tmdb_map: dict,  # source_series_id â†’ tmdb_id
    db: AsyncSession,
    api_key: str = None,
) -> tuple[dict, dict]:
    """
    Fetch and insert all shows in parallel (up to TMDB_CONCURRENCY concurrent requests).
    Returns (show_map: source_idâ†’show.id, show_id_to_tmdb: show.idâ†’series_tmdb_id).
    """
    all_tmdb_ids = sorted({tid for tid in series_tmdb_map.values() if tid})

    # Bulk load already-known shows (chunked to stay under asyncpg's 32767-param limit)
    existing_shows: dict[int, Show] = {}
    if all_tmdb_ids:
        shows_loaded = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.tmdb_id.in_(chunk)),
            all_tmdb_ids,
        )
        for s in shows_loaded:
            existing_shows[s.tmdb_id] = s

    missing = [tid for tid in all_tmdb_ids if tid not in existing_shows]

    # Also re-fetch active shows so new seasons added to TMDB appear without a manual refresh.
    ACTIVE_STATUSES = {"Returning Series", "In Production", "Planned"}
    stale = [
        tid for tid in all_tmdb_ids
        if tid in existing_shows and existing_shows[tid].status in ACTIVE_STATUSES
    ]
    to_fetch = sorted({*missing, *stale})
    print(f"    {len(existing_shows)} shows in DB, fetching {len(missing)} new + {len(stale)} active from TMDB...")

    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)
    fetched: dict[int, dict] = {}

    async def fetch_show(tmdb_id: int):
        async with semaphore:
            try:
                fetched[tmdb_id] = await tmdb.get_show(tmdb_id, api_key=api_key)
            except Exception as e:
                print(f"  Failed to fetch show tmdb={tmdb_id}: {e}")

    if to_fetch:
        await asyncio.gather(*[fetch_show(tid) for tid in to_fetch])

    if fetched:
        # Persist TMDB's TVDB cross-reference on the row (step 1 of
        # docs/tvdb-first-class-plan.md). shows.tvdb_id is unique, so only
        # claim ids no other show holds and that exactly one fetched show
        # wants; the rest are left for link_show_ids to sort out later.
        wanted_tvdb: dict[int, int] = {}
        tvdb_claims: dict[int, int] = {}
        for tmdb_id, d in sorted(fetched.items()):
            ext_tvdb = coerce_id((d.get("external_ids") or {}).get("tvdb_id"))
            if ext_tvdb:
                wanted_tvdb.setdefault(ext_tvdb, tmdb_id)
                tvdb_claims[ext_tvdb] = tvdb_claims.get(ext_tvdb, 0) + 1
        dup_tvdb = {t for t, n in tvdb_claims.items() if n > 1}
        taken_tvdb: dict[int, int | None] = {}
        if wanted_tvdb:
            taken_rows = await _select_in_chunks(
                db,
                lambda chunk: select(Show).where(Show.tvdb_id.in_(chunk)),
                list(wanted_tvdb.keys()),
            )
            taken_tvdb = {s.tvdb_id: s.tmdb_id for s in taken_rows}

        def _claimable_tvdb_id(tmdb_id: int, d: dict) -> int | None:
            ext_tvdb = coerce_id((d.get("external_ids") or {}).get("tvdb_id"))
            if not ext_tvdb or ext_tvdb in dup_tvdb:
                return None
            if ext_tvdb in taken_tvdb and taken_tvdb[ext_tvdb] != tmdb_id:
                return None
            return ext_tvdb

        values = []
        for tmdb_id, d in sorted(fetched.items()):
            values.append({
                "tmdb_id": tmdb_id,
                "tvdb_id": _claimable_tvdb_id(tmdb_id, d),
                "title": d.get("name"),
                "original_title": d.get("original_name"),
                "overview": d.get("overview"),
                "poster_path": tmdb.poster_url(d.get("poster_path")),
                "backdrop_path": tmdb.poster_url(d.get("backdrop_path"), size="w1280"),
                "tmdb_rating": d.get("vote_average"),
                "status": d.get("status"),
                "tagline": d.get("tagline"),
                "first_air_date": d.get("first_air_date"),
                "last_air_date": d.get("last_air_date"),
                "tmdb_data": {
                    "genres": [g["name"] for g in d.get("genres", [])],
                    "external_ids": d.get("external_ids", {}),
                    "original_language": d.get("original_language"),
                    "networks": [
                        {
                            "id": n.get("id"),
                            "name": n.get("name"),
                            "origin_country": n.get("origin_country"),
                            "logo_path": tmdb.poster_url(n.get("logo_path"), size="w185"),
                        }
                        for n in d.get("networks", [])
                        if n.get("name")
                    ],
                    "production_companies": [
                        {
                            "id": company.get("id"),
                            "name": company.get("name"),
                            "origin_country": company.get("origin_country"),
                            "logo_path": tmdb.poster_url(company.get("logo_path"), size="w185"),
                        }
                        for company in d.get("production_companies", [])
                        if company.get("name")
                    ],
                    "created_by": [
                        {"id": creator.get("id"), "name": creator.get("name")}
                        for creator in d.get("created_by", [])
                        if creator.get("name")
                    ],
                    "episode_run_time": d.get("episode_run_time", []),
                    "number_of_seasons": d.get("number_of_seasons"),
                    "number_of_episodes": d.get("number_of_episodes"),
                    "last_air_date": d.get("last_air_date"),
                    "seasons": [
                        {
                            "season_number": s["season_number"],
                            "poster_path": tmdb.poster_url(s.get("poster_path")),
                            "episode_count": s["episode_count"],
                            "name": s["name"],
                            "overview": s.get("overview"),
                            "air_date": s.get("air_date"),
                        }
                        for s in d.get("seasons", [])
                    ],
                },
            })

        # Show has 12 value columns; 32767 / 12 = 2730 rows max per statement.
        # Use BATCH_SIZE (500) to stay well under the asyncpg 32767-parameter limit.
        update_cols = [k for k in values[0].keys() if k not in ("tmdb_id", "tvdb_id")]
        for i in range(0, len(values), BATCH_SIZE):
            chunk = values[i : i + BATCH_SIZE]
            stmt = insert(Show).values(chunk)
            set_ = {k: getattr(stmt.excluded, k) for k in update_cols}
            # Fill a missing tvdb_id on an existing row, never clear or
            # replace one already there.
            set_["tvdb_id"] = func.coalesce(Show.__table__.c.tvdb_id, stmt.excluded.tvdb_id)
            stmt = stmt.on_conflict_do_update(
                index_elements=["tmdb_id"],
                set_=set_,
                where=or_(*(getattr(Show, key).is_distinct_from(value) for key, value in set_.items())),
            )
            stmt = stmt.returning(Show)
            res = await db.execute(stmt.execution_options(populate_existing=True))
            for s in res.scalars().all():
                existing_shows[s.tmdb_id] = s
        # A racing insert with identical metadata is a no-op and has no
        # RETURNING row, but must still appear in the source's show mapping.
        raced = [native for native in fetched if native not in existing_shows]
        if raced:
            for show in await _select_in_chunks(db, lambda chunk: select(Show).where(Show.tmdb_id.in_(chunk)), raced):
                existing_shows[show.tmdb_id] = show

    show_map: dict[str, int] = {}
    show_id_to_tmdb: dict[int, int] = {}
    for source_id, tmdb_id in series_tmdb_map.items():
        show = existing_shows.get(tmdb_id)
        if show:
            show_map[str(source_id)] = show.id
            show_id_to_tmdb[show.id] = show.tmdb_id

    # Whole-series Media rows power AnyList lists and details, while
    # Show rows own episode numbering. Older syncs enriched only Show, leaving
    # a matching Media row without its poster, synopsis, genres, or seasons.
    # Repair those rows from the canonical Show metadata on every successful
    # show mapping. Preserve the tracker-specific catalogue markers stored only
    # on Media so watch history is never invalidated by a metadata refresh.
    if existing_shows:
        media_rows = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(
                Media.tmdb_id.in_(chunk), Media.media_type == MediaType.series
            ),
            list(existing_shows.keys()),
        )
        for media in media_rows:
            show = existing_shows.get(media.tmdb_id)
            if not show:
                continue
            enrich_series_from_show(media, show)

    return show_map, show_id_to_tmdb


async def batch_enrich_items(
    db: AsyncSession,
    items: list[tuple],  # (Media, series_tmdb_id | None)
    api_key: str = None,
    show_title_map: dict[int, str] | None = None,
    user_id: int | None = None,
) -> list[dict]:
    """
    Parallel enrichment for newly created media.
    Episodes: one TMDB /season/{n} call per unique season (3865 calls vs 45k).
    Movies: parallel /movie/{id} calls.
    Returns a list of warning dicts for seasons/items that couldn't be enriched.
    """
    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)
    if show_title_map is None:
        show_title_map = {}

    movies = [m for (m, _) in items if m.media_type == MediaType.movie]
    series = [m for (m, _) in items if m.media_type == MediaType.series]
    episodes = [(m, stid) for (m, stid) in items if m.media_type == MediaType.episode and stid]

    # â”€â”€ Movies: parallel enrichment â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    async def enrich_movie(media: Media):
        async with semaphore:
            await enrich_media(media, api_key=api_key)

    if movies:
        await asyncio.gather(*[enrich_movie(m) for m in movies], return_exceptions=True)

    async def enrich_series(media: Media):
        async with semaphore:
            await enrich_media(media, api_key=api_key)

    if series:
        await asyncio.gather(*[enrich_series(m) for m in series], return_exceptions=True)

    from core import tvdb as tvdb_client

    # â”€â”€ Episodes: one TMDB call per unique (series, season) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    season_to_eps: dict[tuple, list[Media]] = {}
    for media, stid in episodes:
        if media.season_number is not None:
            season_to_eps.setdefault((stid, media.season_number), []).append(media)

    season_data: dict[tuple, dict[int, dict]] = {}
    failed_season_keys: set[tuple] = set()

    async def fetch_season(stid: int, sn: int):
        async with semaphore:
            try:
                d = await tmdb.get_season(stid, sn, api_key=api_key)
                season_data[(stid, sn)] = {ep["episode_number"]: ep for ep in d.get("episodes", [])}
            except Exception as e:
                print(f"  Failed to fetch show={stid} season={sn}: {e}")
                season_data[(stid, sn)] = {}
                failed_season_keys.add((stid, sn))

    if season_to_eps:
        print(f"    Fetching {len(season_to_eps)} seasons from TMDB...")
        await asyncio.gather(
            *[fetch_season(stid, sn) for (stid, sn) in season_to_eps],
            return_exceptions=True,
        )

    # Some shows have season/episode numbering that only lines up under TVDB,
    # not TMDB (#162, #186) - resolve TVDB data for any (show, season) with at
    # least one episode TMDB didn't have, for shows that have a TVDB match.
    tvdb_season_data: dict[tuple, dict[int, dict]] = {}
    seasons_missing_episodes = {
        (stid, sn) for (stid, sn), ep_list in season_to_eps.items()
        if any(m.episode_number not in season_data.get((stid, sn), {}) for m in ep_list)
    }
    if user_id and seasons_missing_episodes:
        needing_tvdb_stids = {stid for (stid, sn) in seasons_missing_episodes}
        shows_result = await db.execute(
            select(Show.tmdb_id, Show.tvdb_id).where(
                Show.tmdb_id.in_(needing_tvdb_stids), Show.tvdb_id.isnot(None)
            )
        )
        tvdb_id_by_stid = {row[0]: row[1] for row in shows_result.all()}
        if tvdb_id_by_stid:

            tvdb_api_key = await settings_store.get_user_tvdb_key(db, user_id)
            if tvdb_api_key:
                tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, user_id))

                async def fetch_tvdb_season(stid: int, sn: int, tvdb_id: int):
                    async with semaphore:
                        try:
                            raw_eps = await tvdb_client.get_series_episodes(tvdb_id, sn, tvdb_api_key, language=tvdb_lang)
                            tvdb_season_data[(stid, sn)] = {e.get("number"): e for e in raw_eps}
                        except Exception:
                            tvdb_season_data[(stid, sn)] = {}

                await asyncio.gather(
                    *[
                        fetch_tvdb_season(stid, sn, tvdb_id_by_stid[stid])
                        for (stid, sn) in seasons_missing_episodes
                        if stid in tvdb_id_by_stid
                    ],
                    return_exceptions=True,
                )

    def apply_ep_data(media: Media, ep: dict) -> None:
        media.tmdb_id = ep.get("id") or media.tmdb_id
        media.title = ep.get("name") or media.title
        media.overview = ep.get("overview")
        media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
        media.release_date = ep.get("air_date")
        media.tmdb_rating = ep.get("vote_average")
        media.runtime = ep.get("runtime") or media.runtime  # see #169
        media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}

    async def apply_tvdb_ep_data(media: Media, raw_ep: dict) -> None:
        await enrich_episode_from_tvdb(media, tvdb_client.format_episode(raw_ep))

    tvdb_resolved_season_keys: set[tuple] = set()
    for (stid, sn), ep_list in season_to_eps.items():
        ep_map = season_data.get((stid, sn), {})
        tvdb_ep_map = tvdb_season_data.get((stid, sn), {})
        for media in ep_list:
            ep = ep_map.get(media.episode_number)
            if ep:
                await apply_media_change_safely(db, media, lambda media=media, ep=ep: apply_ep_data(media, ep))
                continue
            tvdb_ep = tvdb_ep_map.get(media.episode_number)
            if tvdb_ep:
                await apply_media_change_safely(
                    db, media, lambda media=media, tvdb_ep=tvdb_ep: apply_tvdb_ep_data(media, tvdb_ep)
                )
                tvdb_resolved_season_keys.add((stid, sn))

    # Build per-season warning entries (one entry per still-failed season) -
    # a season fully recovered via TVDB doesn't need to warn the user.
    warnings: list[dict] = []
    for (stid, sn) in sorted(failed_season_keys - tvdb_resolved_season_keys):
        warnings.append({
            "show": show_title_map.get(stid, f"TMDB show #{stid}"),
            "tmdb_id": stid,
            "season": sn,
            "affected_episodes": len(season_to_eps.get((stid, sn), [])),
            "reason": "Season not found on TMDB â€” the show may be split into separate series on TMDB",
        })

    return warnings


_STALE_REMOVAL_MIN_EXISTING = 10


_STALE_REMOVAL_MAX_FRACTION = 0.5


async def _remove_stale_collection_files(
    db: AsyncSession,
    user_id: int,
    source: CollectionSource,
    connection_id: int,
    seen_source_ids: set[str],
) -> set[int]:
    """After a full library scan, prunes CollectionFiles for this connection
    whose source_id wasn't seen this run - i.e. it's no longer on the media
    server (see #139: deleting a title in Plex/Jellyfin/Emby never removed it
    from the collection, since sync only ever added/updated). Only safe to
    call when the scan covered the connection's entire selected library, or
    everything not scanned this pass looks "deleted" and gets pruned too."""
    result = await db.execute(
        select(CollectionFile, Collection.media_id)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .where(
            Collection.user_id == user_id,
            CollectionFile.source == source,
            CollectionFile.connection_id == connection_id,
        )
    )
    rows = result.all()
    stale = [(cf, media_id) for cf, media_id in rows if cf.source_id not in seen_source_ids]

    if len(rows) >= _STALE_REMOVAL_MIN_EXISTING and len(stale) / len(rows) > _STALE_REMOVAL_MAX_FRACTION:
        logger.warning(
            "Refusing to prune %d/%d %s collection files for connection %s (user %s) - "
            "this looks like a bad/partial scan rather than real deletions on the server; "
            "skipping stale-collection cleanup for this sync run.",
            len(stale), len(rows), source.value, connection_id, user_id,
        )
        return set()

    from core.sync_reconciliation import collecting
    state = collecting(user_id)
    if state:
        state.collection_removals.append((connection_id, source, set(), set(seen_source_ids)))
        return {media_id for _, media_id in stale}
    removed_media_ids: set[int] = set()
    for collection_file, media_id in stale:
        collection_id = collection_file.collection_id
        await db.delete(collection_file)
        await db.flush()
        remaining = await db.execute(
            select(func.count(CollectionFile.id)).where(
                CollectionFile.collection_id == collection_id
            )
        )
        if remaining.scalar_one() == 0:
            collection = await db.get(Collection, collection_id)
            if collection:
                await db.delete(collection)
                removed_media_ids.add(media_id)
    return removed_media_ids


def _expand_multi_episode_items(items: list, media_type: MediaType, source: CollectionSource) -> list:
    """Jellyfin/Emby can represent multiple episodes muxed into one video file as
    a single library item, exposing the span via IndexNumber..IndexNumberEnd (e.g.
    a cartoon with two episodes per file). sync_items is built around one file ==
    one episode, so expand a combined item into one shallow copy per episode number
    in the range - each copy still points at the same underlying source_id/file, so
    they all end up as separate CollectionFiles on that one Jellyfin item (see #138:
    previously only the first episode of a combined file was ever collected)."""
    if media_type != MediaType.episode or source not in _MEDIA_BROWSER_ITEM_SOURCES:
        return items
    expanded = []
    for item in items:
        start = item.get("IndexNumber")
        end = item.get("IndexNumberEnd")
        if start is not None and end is not None and end > start:
            for ep in range(start, end + 1):
                copy = dict(item)
                copy["IndexNumber"] = ep
                expanded.append(copy)
        else:
            expanded.append(item)
    return expanded


def _canonical_episode_position(
    item: dict, series_tmdb_id: int | None, positions: dict[tuple[int, int], tuple[int, int]]
) -> tuple[int, int] | None:
    """The canonical TMDB (season, episode) of a Jellyfin/Emby episode item, found
    through the episode's own TVDB id (#447), or None to keep the raw numbers.

    The server's SeasonNumber/EpisodeNumber follow whatever metadata provider it
    uses, so they are never assumed to be TVDB's - only an exact episode-id match
    against an EpisodeOrderMapping row counts. A multi-episode file is skipped: its
    ProviderIds belong to the first episode only, not to each expanded copy."""
    if not series_tmdb_id or item.get("IndexNumberEnd") is not None:
        return None
    tvdb_id = jellyfin.get_jellyfin_tvdb_id(item.get("ProviderIds") or {})
    return positions.get((series_tmdb_id, tvdb_id)) if tvdb_id else None


async def _fold_divergent_episodes(
    db: AsyncSession,
    items: list,
    show_map: dict,
    show_id_to_tmdb: dict,
    tvdb_positions: dict[tuple[int, int], tuple[int, int]],
    media_by_episode: dict,
) -> tuple[bool, list[Media]]:
    """#447: settle divergent twins of translated items before the sync loop. Returns
    (changed, moved_rows): changed is True when any row moved or merged, so the caller
    must reload its lookup maps; moved_rows are the rows repositioned onto a canonical
    slot, which still lack their TMDB data and need enriching."""
    # A divergent twin from before this ran (or from the webhook path) holds the
    # watch history. Where the canonical row exists, fold the twin into it; where
    # it was never created, move the twin itself to the canonical position. Either
    # way this sync then neither duplicates the file nor records the watch twice.
    reconcile_show_ids: set[int] = set()
    moved_rows: list[Media] = []
    for it in items:
        sid = show_map.get(str(it.get("SeriesId")))
        pos = _canonical_episode_position(it, show_id_to_tmdb.get(sid), tvdb_positions)
        raw = (sid, it.get("ParentIndexNumber"), it.get("IndexNumber"))
        divergent = media_by_episode.get(raw) if pos and sid else None
        if divergent is None:
            continue
        canonical = media_by_episode.get((sid, *pos))
        if canonical is divergent:
            continue
        if canonical is not None:
            reconcile_show_ids.add(sid)
            continue
        # Only a row provably this very episode may be moved: the raw slot can
        # just as well hold a genuinely different TMDB episode. Same identity
        # rule as reconcile_divergent_episode_media (tmdb_id only as the legacy
        # stand-in for a TVDB id when tvdb_id was never set).
        item_tvdb_id = jellyfin.get_jellyfin_tvdb_id(it.get("ProviderIds") or {})
        row_tvdb_id = divergent.tvdb_id if divergent.tvdb_id is not None else divergent.tmdb_id
        if row_tvdb_id != item_tvdb_id:
            continue
        divergent.season_number, divergent.episode_number = pos
        del media_by_episode[raw]
        media_by_episode[(sid, *pos)] = divergent
        moved_rows.append(divergent)
    if moved_rows:
        await db.flush()
    merged_any = bool(moved_rows)
    for sid in reconcile_show_ids:
        show_row = await db.get(Show, sid)
        if show_row:
            try:
                stats_r = await reconcile_divergent_episode_media(db, show_row)
                merged_any = merged_any or bool(stats_r.get("merged"))
            except Exception:
                logger.exception("Pre-sync episode reconciliation failed for show=%s", sid)
    return merged_any, moved_rows


async def sync_items(
    items: list,
    media_type: MediaType,
    source: CollectionSource,
    db: AsyncSession,
    stats: dict,
    user_id: int,
    job_id: int = None,
    show_map: dict = {},
    api_key: str = None,
    show_id_to_tmdb: dict = {},  # show.id â†’ series tmdb_id, for episode enrichment
    sync_collection: bool = True,
    sync_playback: bool = False,
    sync_watched: bool = True,
    sync_ratings: bool = True,
    new_watched_ids: set[int] | None = None,  # accumulated across calls; mutated in-place
    new_ratings: RatingChanges | None = None,  # accumulated across calls; mutated in-place
    observed_ratings: RatingChanges | None = None,  # complete source values for reviewed media-server pulls
    new_collected_ids: set[int] | None = None,  # accumulated across calls; mutated in-place
    connection_id: int | None = None,
    ratingkey_to_media_id: dict[str, int] | None = None,  # accumulated across calls; mutated in-place
    seen_source_ids: set[str] | None = None,  # accumulated across calls; every source_id encountered this run, used to prune deletions afterward
    push_back: dict[int, str] | None = None,  # accumulated across calls; media_id â†’ source_id of newly collected items Scrob has watched but the server reports unwatched (#420)
    snapshot_started_at: datetime | None = None,
    full_resync: bool = False,
) -> list[dict]:  # returns warnings
    items = _expand_multi_episode_items(items, media_type, source)
    def canonical_order(item):
        native = (get_jellyfin_tmdb_id(item.get('ProviderIds', {}))
                  if source in _MEDIA_BROWSER_ITEM_SOURCES else plex.extract_tmdb_id(item.get('Guid', [])))
        return native or 2**63
    # Concurrent accounts may import the same public identities in reverse
    # provider order. Acquire their unique-index/row locks consistently;
    # the stable sort retains the order of duplicate observations of one title.
    items = sorted(items, key=canonical_order)
    from core.sync_reconciliation import collecting
    collection_stage = collecting(user_id) if sync_collection and connection_id else None
    if collection_stage:
        sync_collection = False
    print(f"  Syncing {len(items)} {media_type.value}s from {source.value}...")

    # â”€â”€ Phase 1: Pre-load existing data (replaces all N+1 queries) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

    # All existing CollectionFiles for this user+source: (source_id, episode_number) â†’
    # (CollectionFile, media_id, Media). Keyed on episode_number too (None for movies,
    # where it's a no-op) so a multi-episode Jellyfin file - several CollectionFiles
    # sharing one source_id - doesn't collide into a single dict entry (see #138).
    files_q = await db.execute(
        select(CollectionFile, Collection.media_id, Media)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .join(Media, Media.id == Collection.media_id)
        .where(Collection.user_id == user_id, CollectionFile.source == source)
    )
    files_rows = files_q.all()
    existing_files: dict[tuple[str, int | None], tuple[CollectionFile, int, Media]] = {
        (f.source_id, m.episode_number): (f, media_id, m) for f, media_id, m in files_rows
    }
    # (media_id, source) â†’ CollectionFile â€” to detect webhook-vs-sync source_id mismatches
    files_by_media_source: dict[tuple[int, CollectionSource], CollectionFile] = {
        (media_id, f.source): f for f, media_id, _ in files_rows
    }

    # All existing Collections for this user: media_id â†’ Collection.id
    # Used to attach new CollectionFiles to existing Collections (multi-source items)
    colls_q = await db.execute(
        select(Collection.id, Collection.media_id).where(Collection.user_id == user_id)
    )
    existing_coll_by_media_id: dict[int, int] = {
        media_id: coll_id for coll_id, media_id in colls_q.all()
    }

    # All relevant media, keyed for O(1) lookup
    media_by_episode: dict[tuple, Media] = {}   # (show_id, season, ep) â†’ Media
    media_by_tmdb: dict[tuple, Media] = {}       # (tmdb_id, media_type) â†’ Media

    if media_type == MediaType.episode:
        show_ids = list(set(show_map.values()))
        if show_ids:
            episodes = await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(Media.media_type == MediaType.episode, Media.show_id.in_(chunk)),
                show_ids,
            )
            for m in episodes:
                media_by_episode[(m.show_id, m.season_number, m.episode_number)] = m
        # Also pre-load orphaned episode rows (show_id=None, created by webhook before first sync)
        # so they can be deduplicated by TMDB ID instead of creating a second row.
        ep_tmdb_ids: set[int] = set()
        for item in items:
            tid = (
                get_jellyfin_tmdb_id(item.get("ProviderIds", {}))
                if source in _MEDIA_BROWSER_ITEM_SOURCES
                else plex.extract_tmdb_id(item.get("Guid", []))
            )
            if tid:
                ep_tmdb_ids.add(tid)
        if ep_tmdb_ids:
            orphans = await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(
                    Media.media_type == MediaType.episode,
                    Media.tmdb_id.in_(chunk),
                    Media.show_id.is_(None),
                ),
                list(ep_tmdb_ids),
            )
            for m in orphans:
                media_by_tmdb[(m.tmdb_id, m.media_type)] = m
    else:
        tmdb_ids: set[int] = set()
        for item in items:
            tid = (
                get_jellyfin_tmdb_id(item.get("ProviderIds", {}))
                if source in _MEDIA_BROWSER_ITEM_SOURCES
                else plex.extract_tmdb_id(item.get("Guid", []))
            )
            if tid:
                tmdb_ids.add(tid)
        if tmdb_ids:
            medias = await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(Media.media_type == media_type, Media.tmdb_id.in_(chunk)),
                list(tmdb_ids),
            )
            for m in medias:
                media_by_tmdb[(m.tmdb_id, m.media_type)] = m

    # #447: Jellyfin/Emby report their own numbering, which for a show whose TVDB and
    # TMDB layouts diverge is not the canonical TMDB position every other path uses.
    # Resolve each item through its episode-level TVDB id so the lookups below land
    # on the canonical row instead of creating a divergent twin on every sync.
    tvdb_positions: dict[tuple[int, int], tuple[int, int]] = {}
    moved_rows: list[Media] = []
    if media_type == MediaType.episode and source in _MEDIA_BROWSER_ITEM_SOURCES and show_ids:
        series_ids = sorted({t for t in show_id_to_tmdb.values() if t})
        item_tvdb_ids = sorted({
            tid for it in items
            if it.get("IndexNumberEnd") is None
            and (tid := jellyfin.get_jellyfin_tvdb_id(it.get("ProviderIds") or {}))
        })
        tvdb_positions = await load_tvdb_episode_id_positions(db, series_ids, item_tvdb_ids)

    if tvdb_positions:
        merged_any, moved_rows = await _fold_divergent_episodes(
            db, items, show_map, show_id_to_tmdb, tvdb_positions, media_by_episode
        )
        if merged_any:
            await db.commit()
            media_by_episode.clear()
            for m in await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(Media.media_type == MediaType.episode, Media.show_id.in_(chunk)),
                show_ids,
            ):
                media_by_episode[(m.show_id, m.season_number, m.episode_number)] = m
            # The CollectionFiles were keyed on the rows' old positions.
            files_q = await db.execute(
                select(CollectionFile, Collection.media_id, Media)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .join(Media, Media.id == Collection.media_id)
                .where(Collection.user_id == user_id, CollectionFile.source == source)
            )
            files_rows = files_q.all()
            existing_files = {(f.source_id, m.episode_number): (f, media_id, m) for f, media_id, m in files_rows}
            files_by_media_source = {(media_id, f.source): f for f, media_id, _ in files_rows}
            colls_q = await db.execute(
                select(Collection.id, Collection.media_id).where(Collection.user_id == user_id)
            )
            existing_coll_by_media_id = {media_id: coll_id for coll_id, media_id in colls_q.all()}

    # Reverse lookup: media.id â†’ Media object (for healing unenriched items in skipped branch)
    media_by_id: dict[int, Media] = {m.id: m for _, _, m in files_rows}
    for m in list(media_by_episode.values()) + list(media_by_tmdb.values()):
        media_by_id[m.id] = m

    # Existing watch event media_ids (only need the int, not the ORM object).
    # existing_completed is the narrower set that actually finished (#253) -
    # Jellyfin/Emby can report PlayCount > 0 with Played still False (started
    # but not yet past their own played-threshold), which already_recorded
    # alone would treat as "nothing to do" forever, even once the server
    # later reports the real completion.
    we_res = await db.execute(select(WatchEvent.media_id, WatchEvent.completed).where(WatchEvent.user_id == user_id))
    we_rows = we_res.all()
    existing_watched: set[int] = {row[0] for row in we_rows}
    existing_completed: set[int] = {row[0] for row in we_rows if row[1]}

    # Rewatch-aware watched dedup: a show mid-rewatch must not skip an episode
    # just because raw history already has it (it always will - that's the
    # point of a rewatch) - it needs to check that rewatch's own progress
    # instead. A play only counts as fresh if the server's own last-played
    # date is after the rewatch started, since Plex/Jellyfin/Emby's "watched"
    # flag stays true forever once set, so every sync would otherwise look
    # like a fresh play for every episode.
    active_rewatches_by_show_id: dict[int, ShowRewatch] = {}
    rewatch_progressed_media_ids: set[int] = set()
    if media_type == MediaType.episode and show_ids:
        active_rewatches_by_show_id = await get_active_rewatches_for_shows(db, user_id, show_ids)
        if active_rewatches_by_show_id:
            progress_q = await db.execute(
                select(RewatchProgress.media_id).where(
                    RewatchProgress.rewatch_id.in_([r.id for r in active_rewatches_by_show_id.values()])
                )
            )
            rewatch_progressed_media_ids = {row[0] for row in progress_q.all()}

    # Existing ratings: media_id â†’ Rating
    if observed_ratings is None:
        rat_res = await db.execute(
            select(Rating).where(
                Rating.user_id == user_id,
                Rating.season_number.is_(None),
                Rating.episode_order.is_(None),
            )
        )
        existing_ratings: dict[int, Rating] = {r.media_id: r for r in rat_res.scalars()}
    else:
        existing_ratings = {}

    # â”€â”€ Phase 2: Main sync loop (no N+1 queries, savepoints for error isolation) â”€â”€
    new_media_for_enrichment: list[tuple] = []  # (Media, series_tmdb_id | None)
    # Rows moved onto their canonical slot above: fill in the TMDB data (and tmdb_id)
    # they never had, exactly like a newly created episode.
    new_media_for_enrichment.extend((m, show_id_to_tmdb.get(m.show_id)) for m in moved_rows)
    skipped_warnings: list[dict] = []

    # Keep allocation, successful-file and date bookkeeping within one batch.
    memberships = CollectionMembershipBatch(db, user_id, existing_coll_by_media_id, stats, new_collected_ids)

    for i, item in enumerate(items):
        if i % BATCH_SIZE == 0 and sync_collection and connection_id is not None and media_type == MediaType.movie:
            natives = [get_jellyfin_tmdb_id(row.get('ProviderIds', {})) if source in _MEDIA_BROWSER_ITEM_SOURCES
                       else plex.extract_tmdb_id(row.get('Guid', [])) for row in items[i:i+BATCH_SIZE]]
            candidates = {media.id for native in natives if (media := media_by_tmdb.get((native, media_type)))
                          and media.id not in existing_coll_by_media_id}
            await memberships.prepare(candidates)
        if (
            i % BATCH_SIZE == 0
            and snapshot_started_at is not None
            and connection_id is not None
            and source in (CollectionSource.nuvio, CollectionSource.stremio)
        ):
            from core.streaming_clear import assert_pull_snapshot_current
            await assert_pull_snapshot_current(
                db, user_id, SimpleNamespace(id=connection_id), snapshot_started_at,
                full_resync=full_resync,
            )
        new_media: Media | None = None
        rating_observation: tuple[RatingKey, float] | None = None
        try:
            async with db.begin_nested():
                if source in _MEDIA_BROWSER_ITEM_SOURCES:
                    source_id = str(item.get("Id"))
                    quality = extract_jellyfin_quality(item)
                    tmdb_id = get_jellyfin_tmdb_id(item.get("ProviderIds", {}))
                    parent_id = item.get("SeriesId")
                    name = item.get("Name")
                    season_num = item.get("ParentIndexNumber")
                    episode_num = item.get("IndexNumber")
                    if tvdb_positions:
                        canonical_pos = _canonical_episode_position(
                            item, show_id_to_tmdb.get(show_map.get(str(parent_id))), tvdb_positions
                        )
                        if canonical_pos:
                            season_num, episode_num = canonical_pos
                else:  # Plex
                    source_id = str(item.get("ratingKey"))
                    quality = plex.extract_quality(item.get("Media", []))
                    tmdb_id = plex.extract_tmdb_id(item.get("Guid", []))
                    parent_id = item.get("grandparentRatingKey")
                    name = item.get("title")
                    season_num = item.get("parentIndex")
                    episode_num = item.get("index")

                added_at = provider_added_at(item, source)

                if seen_source_ids is not None:
                    seen_source_ids.add(source_id)

                file_entry = existing_files.get((source_id, episode_num))
                media_id_for_watch: int | None = None
                heal_collection_id: int | None = None
                new_file_media_id: int | None = None
                show_id: int | None = None  # (re)assigned below for episodes; stays None for movies

                # Detect re-match: same Plex ratingKey but TMDB ID changed.
                # Evict the stale CollectionFile so the item is re-processed below.
                if file_entry and tmdb_id and (sync_collection or collection_stage):
                    _, _existing_media_id, _existing_media = file_entry
                    if _existing_media.tmdb_id is not None and _existing_media.tmdb_id != tmdb_id:
                        stale_file = file_entry[0]
                        stale_collection_id = stale_file.collection_id
                        if collection_stage:
                            collection_stage.collection_deleted.add(stale_file.id)
                        else:
                            await db.delete(stale_file)
                            await db.flush()
                            remaining_q = await db.execute(
                                select(func.count(CollectionFile.id)).where(
                                    CollectionFile.collection_id == stale_collection_id
                                )
                            )
                            if remaining_q.scalar() == 0:
                                stale_coll = await db.get(Collection, stale_collection_id)
                                if stale_coll:
                                    await db.delete(stale_coll)
                                    existing_coll_by_media_id.pop(_existing_media_id, None)
                        existing_files.pop((source_id, episode_num), None)
                        files_by_media_source.pop((_existing_media_id, source), None)
                        file_entry = None

                if file_entry:
                    existing_file, existing_media_id, existing_media_obj = file_entry
                    if sync_collection:
                        # Update quality metadata in-place on the CollectionFile.
                        # Never overwrite language lists with empty â€” bulk endpoints (e.g. Plex
                        # /library/sections/all) often omit Part.Stream data, so an empty result
                        # means "not available here", not "no languages".
                        existing_file.resolution = quality.get("resolution")
                        existing_file.video_codec = quality.get("video_codec")
                        existing_file.audio_codec = quality.get("audio_codec")
                        existing_file.audio_channels = quality.get("audio_channels")
                        if quality.get("audio_languages"):
                            existing_file.audio_languages = quality["audio_languages"]
                        if quality.get("subtitle_languages"):
                            existing_file.subtitle_languages = quality["subtitle_languages"]
                        existing_file.file_path = quality.get("file_path")
                        if connection_id is not None:
                            existing_file.connection_id = connection_id
                        if added_at is not None:
                            existing_file.added_at = added_at
                        heal_collection_id = existing_file.collection_id
                    stats["skipped"] += 1
                    media_id_for_watch = existing_media_id

                    # Heal missing TMDB ID for movies
                    if media_type == MediaType.movie and existing_media_obj.tmdb_id is None and tmdb_id is not None:
                        existing_media_obj = await apply_media_change_safely(
                            db, existing_media_obj, lambda m=existing_media_obj: setattr(m, "tmdb_id", tmdb_id)
                        )
                        if not any(m is existing_media_obj for m, _ in new_media_for_enrichment):
                            new_media_for_enrichment.append((existing_media_obj, None))

                    # Heal unenriched episodes: webhook may have created a Media row
                    # without show_id/poster_path before the first sync ran.
                    if media_type == MediaType.episode:
                        show_id = show_map.get(str(parent_id)) if parent_id else None
                        if show_id:
                            if existing_media_obj and (
                                existing_media_obj.show_id is None
                                or (existing_media_obj.poster_path is None and not existing_media_obj.tmdb_data)
                            ):
                                ep_series_tmdb_id = show_id_to_tmdb.get(show_id)
                                if ep_series_tmdb_id:
                                    existing_media_obj.show_id = show_id
                                    # Also fill in season/episode numbers if the webhook
                                    # created the row without them â€” required for enrichment.
                                    if existing_media_obj.season_number is None and season_num is not None:
                                        existing_media_obj.season_number = season_num
                                    if existing_media_obj.episode_number is None and episode_num is not None:
                                        existing_media_obj.episode_number = episode_num
                                    if not any(m is existing_media_obj for m, _ in new_media_for_enrichment):
                                        new_media_for_enrichment.append((existing_media_obj, ep_series_tmdb_id))
                        else:
                            # Heal missing show_title tag on existing stub episodes (synced before
                            # stub-tagging was introduced). Backfill so match-unmatched-show can find them.
                            if (
                                existing_media_obj.tmdb_id is None
                                and existing_media_obj.show_id is None
                                and not (existing_media_obj.tmdb_data or {}).get("show_title")
                            ):
                                _series_name = (
                                    item.get("SeriesName") if source in _MEDIA_BROWSER_ITEM_SOURCES
                                    else item.get("grandparentTitle")
                                )
                                if _series_name:
                                    existing_media_obj.tmdb_data = {
                                        **(existing_media_obj.tmdb_data or {}),
                                        "show_title": _series_name,
                                    }
                else:
                    show_id = show_map.get(str(parent_id)) if media_type == MediaType.episode else None

                    # For Jellyfin/Emby episodes whose metadata scraping failed: the item title
                    # is often the raw filename (e.g. "Show.Name.S02E01"). Try to salvage the
                    # season/episode numbers from the filename so the item can be stored and
                    # later enriched (or generate a Remap-capable enrichment warning) instead of
                    # being silently skipped as unmatched.
                    if (media_type == MediaType.episode and show_id and not tmdb_id
                            and (season_num is None or episode_num is None)):
                        _m = re.search(r'[Ss](\d+)[Ee](\d+)', name or '')
                        if _m:
                            if season_num is None:
                                season_num = int(_m.group(1))
                            if episode_num is None:
                                episode_num = int(_m.group(2))

                    # Look up existing media from pre-loaded dicts (O(1), no DB query)
                    if media_type == MediaType.episode and show_id:
                        media = media_by_episode.get((show_id, season_num, episode_num))
                        if not media and tmdb_id:
                            # Fallback: catch orphaned rows created by webhook without show_id
                            media = media_by_tmdb.get((tmdb_id, media_type))
                            if media:
                                # Backfill missing show_id so future lookups work correctly
                                media.show_id = show_id
                                media_by_episode[(show_id, season_num, episode_num)] = media
                    elif tmdb_id:
                        media = media_by_tmdb.get((tmdb_id, media_type))
                    else:
                        media = None

                    if media and (media.id, source) in files_by_media_source:
                        # Media has a CollectionFile for this source but a different source_id
                        # (e.g., webhook ratingKey differs from sync ratingKey for the same item).
                        # Update the existing CollectionFile in-place instead of inserting a duplicate.
                        if sync_collection:
                            existing_alt_file = files_by_media_source[(media.id, source)]
                            existing_alt_file.source_id = source_id
                            existing_alt_file.resolution = quality.get("resolution")
                            existing_alt_file.video_codec = quality.get("video_codec")
                            existing_alt_file.audio_codec = quality.get("audio_codec")
                            existing_alt_file.audio_channels = quality.get("audio_channels")
                            if quality.get("audio_languages"):
                                existing_alt_file.audio_languages = quality["audio_languages"]
                            if quality.get("subtitle_languages"):
                                existing_alt_file.subtitle_languages = quality["subtitle_languages"]
                            existing_alt_file.file_path = quality.get("file_path")
                            if connection_id is not None:
                                existing_alt_file.connection_id = connection_id
                            if added_at is not None:
                                existing_alt_file.added_at = added_at
                            # Keep in-memory maps consistent
                            old_source_id = existing_alt_file.source_id
                            existing_files.pop((old_source_id, episode_num), None)
                            existing_files[(source_id, episode_num)] = (existing_alt_file, media.id, tmdb_id)
                            files_by_media_source[(media.id, source)] = existing_alt_file
                            heal_collection_id = existing_alt_file.collection_id
                        stats["skipped"] += 1
                        media_id_for_watch = media.id
                    else:
                        if not media:
                            can_store_stub = False
                            series_name: str | None = None
                            plex_guids: list[str] = []
                            if not tmdb_id:
                                # TV episodes belonging to a known show can still be tracked and
                                # enriched later even without an individual episode TMDB ID (e.g.
                                # Jellyfin hasn't finished fetching episode metadata yet).
                                # Everything else (movies, episodes without show context) is skipped.
                                series_name = (
                                    item.get("SeriesName") if source in _MEDIA_BROWSER_ITEM_SOURCES
                                    else item.get("grandparentTitle")
                                ) if media_type == MediaType.episode else None

                                # Episodes with no TMDB show match but with a known series name,
                                # season, and episode number are stored as stubs so the user can
                                # later match them to TVDB from the Settings warnings panel.
                                # Movies with no TMDB match are stored as stubs so the user can
                                # later match them from the Settings warnings panel.
                                can_store_stub = (
                                    media_type == MediaType.episode
                                    and series_name
                                    and season_num is not None
                                    and episode_num is not None
                                ) or (
                                    media_type == MediaType.movie
                                    and bool(name)
                                )

                                if not (show_id or can_store_stub):
                                    skipped_warnings.append({
                                        "title": name,
                                        "media_type": media_type.value,
                                        "source_id": source_id,
                                        **({"series_name": series_name} if series_name else {}),
                                        "reason": "Unmatched on source â€” no TMDB ID available",
                                    })
                                    stats["skipped"] += 1
                                    raise Exception("Skip this item (unmatched)") # Triggers rollback of the nested transaction

                                # Stub episode/movie: add a warning (for the settings panel) and let the
                                # Media row be created below so the user can match it later.
                                if can_store_stub and not show_id:
                                    plex_guids = [
                                        g["id"] for g in (item.get("Guid") or [])
                                        if isinstance(g, dict) and g.get("id")
                                    ]
                                    skipped_warnings.append({
                                        "title": name,
                                        "media_type": media_type.value,
                                        "source_id": source_id,
                                        **({"series_name": series_name} if series_name else {}),
                                        **({"plex_guids": plex_guids} if plex_guids else {}),
                                        "reason": "Unmatched on source â€” no TMDB ID available",
                                    })

                            media, _created = await create_media_safely(
                                db,
                                tmdb_id,
                                media_type,
                                title=name,
                                show_id=show_id,
                                season_number=season_num,
                                episode_number=episode_num,
                            )
                            new_media = media  # Cache updated after savepoint commits below

                            # Tag stub episodes so the match-unmatched-show endpoint can find them
                            if can_store_stub and not show_id and media.tmdb_data is None and media_type == MediaType.episode:
                                media.tmdb_data = {
                                    "show_title": series_name,
                                    **({"plex_guids": plex_guids} if plex_guids else {}),
                                }

                            ep_series_tmdb_id = show_id_to_tmdb.get(show_id) if show_id else None
                            if tmdb_id or ep_series_tmdb_id:
                                new_media_for_enrichment.append((media, ep_series_tmdb_id))

                        if sync_collection:
                            coll_id = existing_coll_by_media_id.get(media.id)
                            if coll_id is None:
                                # Upsert guards against races between concurrent
                                # webhooks / savepoint rollbacks that desynchronise the
                                # in-memory dict from the DB. On conflict the row already
                                # exists, so keep whichever add-date is earlier rather
                                # than leaving it on the row's insert time.
                                coll_values = {"user_id": user_id, "media_id": media.id}
                                if added_at is not None:
                                    coll_values["added_at"] = added_at
                                coll_stmt = insert(Collection).values(**coll_values)
                                if added_at is not None:
                                    coll_stmt = coll_stmt.on_conflict_do_update(
                                        constraint="uq_collection_user_media",
                                        set_={"added_at": func.least(Collection.added_at, coll_stmt.excluded.added_at)},
                                    )
                                else:
                                    coll_stmt = coll_stmt.on_conflict_do_nothing(constraint="uq_collection_user_media")
                                await db.execute(coll_stmt)
                                await db.flush()
                                coll_result = await db.execute(
                                    select(Collection.id).where(
                                        Collection.user_id == user_id,
                                        Collection.media_id == media.id,
                                    )
                                )
                                coll_id = coll_result.scalar_one()
                                existing_coll_by_media_id[media.id] = coll_id
                                stat_key = "movies" if media_type == MediaType.movie else "series" if media_type == MediaType.series else "episodes"
                                stats[stat_key] = stats.get(stat_key, 0) + 1
                                if new_collected_ids is not None:
                                    new_collected_ids.add(media.id)
                            # else: collection already exists from another source â€” just add the file
                            db.add(CollectionFile(
                                collection_id=coll_id,
                                connection_id=connection_id,
                                source=source,
                                source_id=source_id,
                                added_at=added_at,
                                file_path=quality.get("file_path"),
                                resolution=quality.get("resolution"),
                                video_codec=quality.get("video_codec"),
                                audio_codec=quality.get("audio_codec"),
                                audio_channels=quality.get("audio_channels"),
                                audio_languages=quality.get("audio_languages"),
                                subtitle_languages=quality.get("subtitle_languages"),
                            ))
                            heal_collection_id = coll_id
                            new_file_media_id = media.id
                        media_id_for_watch = media.id

                if ratingkey_to_media_id is not None and media_id_for_watch is not None:
                    ratingkey_to_media_id[source_id] = media_id_for_watch

                if media_id_for_watch is not None:
                    watch_state = extract_watch_state(item, source)
                    if sync_playback:
                        from core.server_personal import import_progress
                        if watch_state["completed"]:
                            # Media servers may retain the previous playback
                            # tick after marking an item played. Completion is
                            # authoritative for Continue Watching, so never
                            # recreate a progress row from that stale tick.
                            await db.execute(
                                delete(PlaybackProgress).where(
                                    PlaybackProgress.user_id == user_id,
                                    PlaybackProgress.media_id == media_id_for_watch,
                                )
                            )
                        else:
                            await import_progress(db, user_id, media_id_for_watch, item, source.value,
                                                  watch_state["last_played"])
                    if sync_watched and watch_state["completed"]:
                        from core.sync_reconciliation import collect_watch
                        collect_watch(media_id_for_watch, watch_state["last_played"])
                    if sync_watched and watch_state["completed"]:
                        from core.watch_dates import (
                            inferred_watch_datetime,
                            reconcile_inferred_watch_date,
                        )
                        shared_date = bool((item.get('UserData') or {}).get('SharedWatchDate'))
                        if not shared_date and watch_state["completed"] and watch_state["last_played"] is not None:
                            await reconcile_inferred_watch_date(
                                db, user_id, media_id_for_watch, watch_state["last_played"],
                                authoritative=source in (CollectionSource.stremio, CollectionSource.nuvio),
                            )
                        already_recorded = media_id_for_watch in existing_watched
                        rewatch_eligible = not shared_date and is_fresh_rewatch_play(
                            already_recorded,
                            media_type,
                            show_id,
                            media_id_for_watch,
                            active_rewatches_by_show_id,
                            rewatch_progressed_media_ids,
                            watch_state["last_played"],
                        )
                        # An existing record that never actually completed (#253 -
                        # e.g. Jellyfin/Emby reporting PlayCount > 0 while Played is
                        # still False, a partial watch under their own played
                        # threshold) must not block recording the real completion
                        # once the server later reports it - only a record that's
                        # ALREADY completed counts as nothing new to do here.
                        needs_completion = watch_state["completed"] and media_id_for_watch not in existing_completed
                        # A completion webhook may have inserted a provisional
                        # event before the scheduled provider pull supplied its
                        # authoritative play date. Reconcile that row in place.
                        if watch_state["completed"] and watch_state["last_played"] is not None:
                            provisional = (await db.execute(select(WatchEvent).where(
                                WatchEvent.user_id == user_id, WatchEvent.media_id == media_id_for_watch,
                                WatchEvent.completed.is_(True), WatchEvent.provisional.is_(True),
                            ).order_by(WatchEvent.watched_at.desc()).limit(1))).scalar_one_or_none()
                            if provisional is not None:
                                provisional.watched_at = watch_state["last_played"]
                                provisional.provisional = False
                                continue
                        if not already_recorded or rewatch_eligible or needs_completion:
                            # Keep the estimate replaceable if a later pull
                            # supplies the server's actual play date.
                            watch_event = WatchEvent(
                                user_id=user_id,
                                media_id=media_id_for_watch,
                                watched_at=watch_state["last_played"] or inferred_watch_datetime(),
                                date_inferred=watch_state["last_played"] is None or shared_date,
                                date_shared=shared_date,
                                completed=watch_state["completed"],
                                play_count=max(1, watch_state["play_count"]),
                                progress_percent=1.0 if watch_state["completed"] else 0.0,
                            )
                            add_watch_event(db, watch_event)
                            if watch_state["completed"]:
                                await db.flush()
                                await record_rewatch_progress(db, user_id, media_id_for_watch, watch_event.id)
                                existing_completed.add(media_id_for_watch)
                            existing_watched.add(media_id_for_watch)
                            if rewatch_eligible:
                                rewatch_progressed_media_ids.add(media_id_for_watch)
                            # Only finished plays fan out - mark_watched is
                            # all-or-nothing, so pushing a merely started item
                            # (#253) marks it fully watched on the other side.
                            if new_watched_ids is not None and watch_state["completed"]:
                                new_watched_ids.add(media_id_for_watch)

                    if (
                        push_back is not None
                        and new_file_media_id == media_id_for_watch
                        and not watch_state["completed"]
                        and media_id_for_watch in existing_completed
                    ):
                        push_back[media_id_for_watch] = source_id

                    if sync_ratings and watch_state["user_rating"] is not None:
                        if observed_ratings is not None:
                            rating_observation = ((media_id_for_watch, None), watch_state["user_rating"])
                        else:
                            existing_r = existing_ratings.get(media_id_for_watch)
                            if not existing_r or existing_r.rating != watch_state["user_rating"]:
                                if existing_r:
                                    existing_r.rating = watch_state["user_rating"]
                                else:
                                    new_r = Rating(user_id=user_id, media_id=media_id_for_watch, rating=watch_state["user_rating"])
                                    db.add(new_r)
                                    existing_ratings[media_id_for_watch] = new_r
                                if new_ratings is not None:
                                    new_ratings[(media_id_for_watch, None)] = watch_state["user_rating"]

            # Savepoint committed, so queue the collection's add-date only now:
            # an item that rolled back must not leave a heal behind for work
            # that was undone.
            memberships.record_file(new_file_media_id, added_at)
            if collection_stage and media_id_for_watch is not None:
                collection_stage.collection_files[(connection_id, media_id_for_watch, source_id)] = (
                    connection_id, media_id_for_watch, source_id, source, added_at, dict(quality))
                if media_id_for_watch not in existing_coll_by_media_id and new_collected_ids is not None:
                    new_collected_ids.add(media_id_for_watch)
                if media_id_for_watch not in existing_coll_by_media_id:
                    stat_key = "movies" if media_type == MediaType.movie else "series" if media_type == MediaType.series else "episodes"
                    stats[stat_key] = stats.get(stat_key, 0) + 1
                    existing_coll_by_media_id[media_id_for_watch] = -1  # Staged, allocated at reconciliation.
            memberships.heal_date(heal_collection_id, added_at)
            if rating_observation is not None and observed_ratings is not None:
                observed_ratings[rating_observation[0]] = rating_observation[1]

            # Savepoint committed - update pre-loaded caches so duplicates within the
            # same sync batch reuse the newly created media instead of creating another.
            if new_media:
                if media_type == MediaType.episode and new_media.show_id:
                    media_by_episode[(new_media.show_id, new_media.season_number, new_media.episode_number)] = new_media
                elif new_media.tmdb_id:
                    media_by_tmdb[(new_media.tmdb_id, new_media.media_type)] = new_media

        except Exception as e:
            if str(e) == "Skip this item (unmatched)":
                continue
            # Savepoint already rolled back â€” remove the enrichment entry we may have queued
            if new_media and new_media_for_enrichment and new_media_for_enrichment[-1][0] is new_media:
                new_media_for_enrichment.pop()
            stats["errors"] += 1
            print(f"    Error syncing item {i}: {e}")

        if (i + 1) % BATCH_SIZE == 0:
            await memberships.flush()
            await db.commit()
            if job_id:
                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(processed_items=SyncJob.processed_items + BATCH_SIZE, updated_at=func.now())
                )
                await db.commit()
                await raise_if_cancelled(db, job_id)
            print(f"    Processed {i+1}/{len(items)} items...")

    await memberships.flush()
    await db.commit()
    processed_remainder = len(items) % BATCH_SIZE
    if job_id and processed_remainder > 0:
        await db.execute(
            update(SyncJob)
            .where(SyncJob.id == job_id)
            .values(processed_items=SyncJob.processed_items + processed_remainder, updated_at=func.now())
        )
        await db.commit()
        await raise_if_cancelled(db, job_id)

    # â”€â”€ Phase 3: Batch enrich newly created media â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    warnings: list[dict] = []
    if new_media_for_enrichment:
        unique_seasons = len({(stid, m.season_number) for m, stid in new_media_for_enrichment if m.media_type == MediaType.episode and stid})
        print(f"  Enriching {len(new_media_for_enrichment)} new items ({unique_seasons} unique seasons)...")

        # Build series_tmdb_id â†’ source title map so warnings can name the show
        series_title_map: dict[int, str] = {}
        if media_type == MediaType.episode:
            for item in items:
                if source in _MEDIA_BROWSER_ITEM_SOURCES:
                    parent_id = str(item.get("SeriesId", ""))
                    title = item.get("SeriesName")
                else:
                    parent_id = str(item.get("grandparentRatingKey", ""))
                    title = item.get("grandparentTitle")
                if parent_id and title:
                    show_id = show_map.get(parent_id)
                    if show_id:
                        series_tmdb_id = show_id_to_tmdb.get(show_id)
                        if series_tmdb_id:
                            series_title_map[series_tmdb_id] = title

        warnings = await batch_enrich_items(
            db, new_media_for_enrichment, api_key=api_key, show_title_map=series_title_map, user_id=user_id
        )
        await db.commit()

    all_warnings = skipped_warnings + warnings
    print(f"  Finished syncing {media_type.value}s. Stats: {stats}")
    return all_warnings

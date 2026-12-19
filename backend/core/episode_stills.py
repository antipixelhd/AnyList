"""Verified-absence and provider-cooldown state for on-demand episode stills."""
import asyncio
from datetime import date, datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.tracking_metadata import FINAL_SHOW_STATUSES
from models import UserSettings
from models.catalogue import MetadataSnapshot

PROVIDER = 'tracking'
KIND = 'episode_stills'
RECENT_ABSENCE_TTL = 6 * 3600
OLDER_ABSENCE_TTL = 7 * 86400
RECENT_WINDOW_DAYS = 14
DEFAULT_COOLDOWN = 300
AUTH_COOLDOWN = 900
MIN_RETRY_AFTER = 60
MAX_RETRY_AFTER = 3600


def utc_timestamp(now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return int(current.timestamp())


def absence_ttl(media, episode, now: datetime | None = None) -> int:
    """Use shorter absence reuse near air date or unknown dates, longer for older/ended shows."""
    status = getattr(media, 'status', None) or (getattr(media, 'tmdb_data', None) or {}).get('status')
    if status in FINAL_SHOW_STATUSES:
        return OLDER_ABSENCE_TTL
    raw_date = getattr(episode, 'release_date', None)
    if isinstance(raw_date, str) and len(raw_date) >= 10:
        try:
            aired = date.fromisoformat(raw_date[:10])
        except ValueError:
            return RECENT_ABSENCE_TTL
        today = (now or datetime.now(timezone.utc)).date()
        if (today - aired).days > RECENT_WINDOW_DAYS:
            return OLDER_ABSENCE_TTL
    return RECENT_ABSENCE_TTL


def error_cooldown_seconds(error: BaseException) -> int:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in (429, 503):
            raw = error.response.headers.get('retry-after')
            if raw and raw.strip().isdigit():
                return max(MIN_RETRY_AFTER, min(MAX_RETRY_AFTER, int(raw.strip())))
            return DEFAULT_COOLDOWN
        if status in (401, 403):
            return AUTH_COOLDOWN
    return DEFAULT_COOLDOWN


def _prune_state(coverage: dict | None, stamp: int) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    raw = coverage if isinstance(coverage, dict) else {}
    absent: dict[str, dict[str, int]] = {}
    for episode_id, providers in (raw.get('absent') or {}).items():
        if not isinstance(providers, dict):
            continue
        live = {name: int(until) for name, until in providers.items()
                if isinstance(until, (int, float)) and int(until) > stamp}
        if live:
            absent[str(episode_id)] = live
    cooldown = {scope: int(until) for scope, until in (raw.get('cooldown') or {}).items()
                if isinstance(until, (int, float)) and int(until) > stamp}
    return absent, cooldown


async def _viewer_key_scopes(db, viewer) -> tuple[str, str]:
    if viewer is None or not isinstance(db, AsyncSession):
        return 'tvdb', 'tmdb'
    row = (await db.execute(
        select(UserSettings.tvdb_api_key, UserSettings.tmdb_api_key).where(UserSettings.user_id == viewer.id)
    )).one_or_none()
    has_tvdb = bool(row and row.tvdb_api_key)
    has_tmdb = bool(row and row.tmdb_api_key)
    return (f'tvdb:u:{viewer.id}' if has_tvdb else 'tvdb',
            f'tmdb:u:{viewer.id}' if has_tmdb else 'tmdb')


async def _load_state(db, media_id: int, stamp: int) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    if not isinstance(db, AsyncSession):
        return {}, {}
    coverage = await db.scalar(select(MetadataSnapshot.coverage).where(
        MetadataSnapshot.provider == PROVIDER,
        MetadataSnapshot.kind == KIND,
        MetadataSnapshot.external_id == str(media_id),
    ))
    return _prune_state(coverage, stamp)


async def _save_state(
    db, media_id: int, stamp: int,
    *,
    found_ids: set[str],
    new_absent: dict[str, dict[str, int]],
    new_cooldowns: dict[str, int],
) -> None:
    if not isinstance(db, AsyncSession):
        return
    if not found_ids and not new_absent and not new_cooldowns:
        return
    await db.execute(insert(MetadataSnapshot).values(
        provider=PROVIDER, kind=KIND, external_id=str(media_id), payload={}, coverage={},
    ).on_conflict_do_nothing(constraint='uq_catalogue_snapshot'))
    row = await db.scalar(select(MetadataSnapshot).where(
        MetadataSnapshot.provider == PROVIDER,
        MetadataSnapshot.kind == KIND,
        MetadataSnapshot.external_id == str(media_id),
    ).with_for_update())
    if row is None:
        return
    absent, cooldown = _prune_state(row.coverage, stamp)
    for episode_id in found_ids:
        absent.pop(episode_id, None)
    for episode_id, providers in new_absent.items():
        if episode_id in found_ids:
            continue
        slot = absent.setdefault(episode_id, {})
        for provider, until in providers.items():
            slot[provider] = max(slot.get(provider, 0), until)
    for scope, until in new_cooldowns.items():
        cooldown[scope] = max(cooldown.get(scope, 0), until)
    row.coverage = {'absent': absent, 'cooldown': cooldown}
    row.fetched_at = datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None)


async def resolve_missing_stills(
    db,
    media,
    missing: list,
    *,
    viewer,
    tvdb_id: int | None,
    get_tvdb_key,
    get_tmdb_key,
    now: datetime | None = None,
) -> dict[str, str]:
    """Fetch only episodes not covered by recent verified absence or provider cooldown."""
    current = now or datetime.now(timezone.utc)
    stamp = utc_timestamp(current)
    catalogue_provider = (media.tmdb_data or {}).get('tracking_catalogue_provider', 'tmdb')
    absent, cooldown = await _load_state(db, getattr(media, 'id', 0), stamp)
    tvdb_scope, tmdb_scope = await _viewer_key_scopes(db, viewer)

    images: dict[str, str] = {}
    new_absent: dict[str, dict[str, int]] = {}
    new_cooldowns: dict[str, int] = {}

    tvdb_candidates = [
        episode for episode in missing
        if (catalogue_provider == 'tvdb' or episode.tvdb_id)
        and absent.get(str(episode.id), {}).get('tvdb', 0) <= stamp
    ]
    if tvdb_id and tvdb_candidates and cooldown.get(tvdb_scope, 0) <= stamp:
        key = await get_tvdb_key(db, viewer.id if viewer else -1)
        if key:
            from core import tvdb
            try:
                rows = await tvdb.get_series_episodes(tvdb_id, None, key, complete=True)
            except Exception as error:
                new_cooldowns[tvdb_scope] = stamp + error_cooldown_seconds(error)
            else:
                if not isinstance(rows, list):
                    new_cooldowns[tvdb_scope] = stamp + DEFAULT_COOLDOWN
                else:
                    by_id = {row.get('id'): row for row in rows if isinstance(row, dict) and row.get('id')}
                    by_position = {
                        (row.get('seasonNumber'), row.get('number')): row
                        for row in rows if isinstance(row, dict)
                    }
                    for episode in tvdb_candidates:
                        row = by_id.get(episode.tvdb_id) if episode.tvdb_id else None
                        if not row and catalogue_provider == 'tvdb':
                            row = by_position.get((episode.season_number, episode.episode_number))
                        image = tvdb.format_episode(row).get('image_url') if row else None
                        if image:
                            images[str(episode.id)] = image
                            episode.poster_path = image
                        else:
                            ttl = absence_ttl(media, episode, current)
                            new_absent.setdefault(str(episode.id), {})['tvdb'] = stamp + ttl

    if media.tmdb_id and catalogue_provider == 'tmdb':
        tmdb_candidates = [
            episode for episode in missing
            if str(episode.id) not in images
            and absent.get(str(episode.id), {}).get('tmdb', 0) <= stamp
        ]
        if tmdb_candidates and cooldown.get(tmdb_scope, 0) <= stamp:
            tmdb_key = await get_tmdb_key(db, viewer.id if viewer else -1)
            if tmdb_key:
                from core import tmdb
                semaphore = asyncio.Semaphore(3)

                async def season_artwork(number: int) -> tuple[int, dict | None, int | None]:
                    async with semaphore:
                        try:
                            data = await tmdb.get_season(media.tmdb_id, number, api_key=tmdb_key)
                            if not isinstance(data, dict):
                                return number, None, DEFAULT_COOLDOWN
                            return number, {
                                row.get('episode_number'): row.get('still_path')
                                for row in data.get('episodes', []) if row.get('still_path')
                            }, None
                        except Exception as error:
                            return number, None, error_cooldown_seconds(error)

                season_results = await asyncio.gather(*(
                    season_artwork(number)
                    for number in sorted({episode.season_number for episode in tmdb_candidates})
                ))
                season_images: dict[int, dict] = {}
                max_cooldown = 0
                for number, found, delay in season_results:
                    if delay is not None:
                        max_cooldown = max(max_cooldown, delay)
                    elif found is not None:
                        season_images[number] = found
                if max_cooldown:
                    new_cooldowns[tmdb_scope] = stamp + max_cooldown
                for episode in tmdb_candidates:
                    if episode.season_number not in season_images:
                        continue
                    image = season_images[episode.season_number].get(episode.episode_number)
                    if image:
                        images[str(episode.id)] = image
                        episode.poster_path = image
                    else:
                        ttl = absence_ttl(media, episode, current)
                        new_absent.setdefault(str(episode.id), {})['tmdb'] = stamp + ttl

    state_changed = bool(new_absent or new_cooldowns or (images and set(images) & set(absent)))
    if state_changed:
        await _save_state(
            db, getattr(media, 'id', 0), stamp,
            found_ids=set(images),
            new_absent=new_absent,
            new_cooldowns=new_cooldowns,
        )
    if images or state_changed:
        await db.commit()
    return images

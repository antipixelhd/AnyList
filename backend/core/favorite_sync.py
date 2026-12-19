"""Reconcile confirmed favorites independently of tracking, ratings and membership."""
import asyncio
from datetime import datetime
import http.client
import json
from urllib.parse import urlencode

import httpx
from sqlalchemy import select

from core import catalog_import, trakt, trakt_auth
from core.sync_reconciliation import (Observation, Reconciliation, collecting, resolve,
                                      _review, _retire_review, approved_source, source_key)
from models import Media, MediaServerConnection, User, UserSettings
from models.tracking import FavoriteSync, MediaFavorite, TrackedEntry

PROVIDERS = ("jellyfin", "emby", "stremio")


def _likes(method, token, cid, kind, status=None):
    # The GET API requires a query credential. Keep it out of HTTP request logs
    # and never forward it through a redirect or persist a remote error body.
    params = dict(authToken=token, mediaId=cid, mediaType=kind)
    connection = http.client.HTTPSConnection("likes.stremio.com", timeout=12)
    try:
        path = "/api/get_status?" + urlencode(params) if method == "GET" else "/api/send"
        body = json.dumps(dict(params, status=status)) if method == "POST" else None
        connection.request(method, path, body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Stremio Love returned HTTP {response.status}")
        if method == "GET":
            value = json.loads(response.read(65536))["status"]
            if value not in (None, "loved", "liked", "watched"):
                raise ValueError("Unrecognized Stremio reaction")
            return value
    finally:
        connection.close()


async def set_love(conn, media, desired, cid=None):
    cid = cid or media.imdb_id
    if not cid:
        raise ValueError("Missing Stremio identity")
    args = conn.token, cid, media.media_type.value
    current = await asyncio.to_thread(_likes, "GET", *args)
    if (current == "loved") == desired:
        return
    await asyncio.to_thread(_likes, "POST", *args, "loved" if desired else None)
    if (await asyncio.to_thread(_likes, "GET", *args) == "loved") != desired:
        raise RuntimeError("Stremio Love change not confirmed")


async def pull_love(db, conn, items, api_key):
    from core.server_sync import _resolve_nuvio_tmdb_ids, _stremio_valid_content_id
    from models.base import CollectionSource
    # Love changes do not advance the library cursor. Include previously known
    # titles even on incremental pulls. Never infer removal from a missing ID.
    candidates = {(r["_id"], r["type"]): r.get("name") for r in items
                  if r.get("type") in ("movie", "series") and _stremio_valid_content_id(r.get("_id"))}
    key = source_key(conn.type, conn.id)
    previous = {}
    for row in await db.scalars(select(FavoriteSync).where(FavoriteSync.user_id == conn.user_id)):
        saved = row.observed.get(key)
        if saved and saved.get("version") == conn.identity_version and saved.get("cid"):
            pair = saved["cid"], saved["kind"]
            previous[pair] = row.media_id
            candidates.setdefault(pair, None)
    pairs = list(candidates)
    values = {}
    for offset in range(0, len(pairs), 6):
        batch = pairs[offset:offset+6]
        statuses = await asyncio.gather(*(asyncio.to_thread(_likes, "GET", conn.token, *pair)
                                          for pair in batch))
        for pair, status in zip(batch, statuses):
            if status == "loved" or pair in previous:
                values[pair] = status == "loved"
    records = [dict(content_id=cid, content_type=kind) for cid, kind in values if (cid, kind) not in previous]
    mappings = await _resolve_nuvio_tmdb_ids(records, db, conn.user_id, api_key, CollectionSource.stremio)
    observations = {}
    for (cid, kind), value in values.items():
        mid = previous.get((cid, kind))
        if mid is None:
            if not mappings.get(cid):
                continue
            create = catalog_import.get_or_create_movie_media if kind == "movie" else catalog_import.get_or_create_series_media
            media = await create(db, mappings[cid], candidates[(cid, kind)] or cid, api_key)
            mid = media.id
        observations[mid] = dict(value=value, cid=cid, kind=kind)
    await observe(db, conn.user_id, conn, observations, complete=False)
    return sum(values.values())


async def pull_trakt(db, settings, token, api_key):
    async with httpx.AsyncClient(timeout=trakt.TIMEOUT) as client:
        rows = await trakt._get_all_pages(client, "/sync/favorites", trakt._headers(settings.trakt_client_id, token))
    values = {}
    for row in rows:
        kind = row["type"]
        if kind not in ("movie", "show"):
            continue
        title = row[kind]
        tid = title["ids"]["tmdb"]
        if not tid:
            raise ValueError("Incomplete Trakt favorite identity")
        create = catalog_import.get_or_create_movie_media if kind == "movie" else catalog_import.get_or_create_series_media
        media = await create(db, tid, title["title"], api_key)
        values[media.id] = True
    await observe(db, settings.user_id, None, values, complete=True)
    return len(values)


async def set_trakt(db, settings, media, desired):
    from core.cloud_reconciliation import require_cloud_reconciliation
    await require_cloud_reconciliation(db, settings.user_id, "trakt")
    token = await trakt_auth.ensure_valid_trakt_token(db, settings)
    category = "movies" if media.media_type.value == "movie" else "shows"
    path = "/sync/favorites" + ("" if desired else "/remove")
    async with httpx.AsyncClient(timeout=trakt.TIMEOUT) as client:
        response = await client.post(trakt.TRAKT_BASE + path, headers=trakt._headers(settings.trakt_client_id, token),
                                     json={category: [{"ids": {"tmdb": media.tmdb_id}}]})
        response.raise_for_status()
        result = response.json()
        if result.get("not_found", {}).get(category) or not any(
                category in result.get(field, {}) for field in ("added", "existing", "deleted")):
            raise RuntimeError("Trakt favorite change not confirmed")


async def destinations(db, user_id):
    connections = await db.scalars(select(MediaServerConnection).where(
        MediaServerConnection.user_id == user_id, MediaServerConnection.type.in_(PROVIDERS),
        MediaServerConnection.push_favorites.is_(True)))
    targets = {source_key(c.type, c.id): c for c in connections}
    settings = await db.scalar(select(UserSettings).where(UserSettings.user_id == user_id))
    if settings and settings.trakt_push_favorites and settings.trakt_access_token:
        targets["trakt"] = settings
    return targets


def enqueue(row, targets, desired, exclude=()):
    row.pending = {key: dict(value=desired, version=getattr(target, "identity_version", 0))
                   for key, target in targets.items() if key not in exclude}


async def local_edit(db, user_id, mid, desired):
    row = await db.get(FavoriteSync, (user_id, mid))
    if row is None:
        row = FavoriteSync(user_id=user_id, media_id=mid, observed={})
        db.add(row)
    row.changed_at = datetime.utcnow()
    enqueue(row, await destinations(db, user_id), desired)
    await _retire_review(db, Reconciliation(user_id), mid, "favorite_conflict")
    return bool(row.pending)


async def observe(db, user_id, conn, values, *, complete):
    state = collecting(user_id)
    source = source_key(conn.type, conn.id) if conn else "trakt"
    snapshots = {source: (getattr(conn, "identity_version", 0), values, complete)}
    if state:
        state.favorites.update(snapshots)
    else:
        await db.execute(select(User.id).where(User.id == user_id).with_for_update())
        state = Reconciliation(user_id, favorites=snapshots)
        state.collecting = False
        await reconcile(db, state)


async def set_local(db, uid, mid, value):
    favorite = await db.get(MediaFavorite, (uid, mid))
    if value and favorite is None:
        db.add(MediaFavorite(user_id=uid, media_id=mid))
    elif not value and favorite:
        await db.delete(favorite)
    entry = await db.scalar(select(TrackedEntry).where(TrackedEntry.user_id == uid, TrackedEntry.media_id == mid))
    if entry:
        entry.favorite = value


async def reconcile(db, state):
    if not state.favorites:
        return
    uid = state.user_id
    rows = {r.media_id: r for r in await db.scalars(select(FavoriteSync).where(FavoriteSync.user_id == uid))}
    local_ids = set(await db.scalars(favorite_ids(uid)))
    targets = await destinations(db, uid)
    grouped = {}
    for key, (version, values, complete) in state.favorites.items():
        if key != "trakt":
            conn = await db.get(MediaServerConnection, int(key.split(":")[1]))
            if not conn or conn.user_id != uid or not conn.sync_favorites or conn.identity_version != version:
                continue
        ids = set(values)
        if complete:
            ids.update(mid for mid, row in rows.items() if row.observed.get(key, {}).get("value"))
        for mid in ids:
            row = rows.get(mid)
            if row is None:
                rows[mid] = row = FavoriteSync(user_id=uid, media_id=mid, observed={}, pending={})
                db.add(row)
            old = row.observed.get(key, {})
            if old.get("version") != version:
                old = {}
            item = values.get(mid, False)
            item = item if isinstance(item, dict) else dict(value=item)
            row.observed = {**row.observed, key: dict(item, version=version)}
            if key in row.pending and row.pending[key]["version"] == version:
                continue
            grouped.setdefault(mid, []).append(Observation(key, item["value"], previous=old.get("value", False)))
    for mid, observations in grouped.items():
        row = rows[mid]
        local = mid in local_ids
        decision = resolve(local, row.changed_at, observations, started_at=state.started_at)
        if decision.conflict:
            await _review(db, state, mid, "favorite", decision, observations)
        elif decision.sources and not row.pending and decision.value != local:
            await _retire_review(db, state, mid, "favorite_conflict")
            await set_local(db, uid, mid, decision.value)
            row.changed_at = state.started_at
            if any([await approved_source(db, uid, source) for source in decision.sources]):
                enqueue(row, targets, decision.value, decision.sources)
    await db.flush()


def favorite_ids(uid):
    return select(MediaFavorite.media_id).where(MediaFavorite.user_id == uid).union(
        select(TrackedEntry.media_id).where(TrackedEntry.user_id == uid, TrackedEntry.favorite.is_(True)))


async def seed(db, uid, key):
    await db.execute(select(User.id).where(User.id == uid).with_for_update())
    targets = await destinations(db, uid)
    if key not in targets:
        return
    for mid in await db.scalars(favorite_ids(uid)):
        row = await db.get(FavoriteSync, (uid, mid))
        if row is None:
            row = FavoriteSync(user_id=uid, media_id=mid, observed={}, pending={})
            db.add(row)
        version = getattr(targets[key], "identity_version", 0)
        old = row.observed.get(key, {})
        if old.get("version") != version or not old.get("value"):
            row.pending = {**row.pending, key: dict(value=True, version=version)}
    await db.commit()
    await dispatch(db, uid, only=key)


async def dispatch(db, uid, *, only=None):
    from core.tracking_snapshot import require_stream_reconciliation
    from core.pull_cycle import is_active
    if is_active(uid):
        return
    await db.execute(select(User.id).where(User.id == uid).with_for_update())
    targets = await destinations(db, uid)
    rows = await db.scalars(select(FavoriteSync).where(FavoriteSync.user_id == uid, FavoriteSync.pending != {})
                            .order_by(FavoriteSync.attempted_at.asc().nulls_first(), FavoriteSync.media_id).limit(25))
    for row in rows:
        media = await db.get(Media, row.media_id)
        pending = dict(row.pending)
        for key, task in row.pending.items():
            if only and key != only:
                continue
            target = targets.get(key)
            if not target or task["version"] != getattr(target, "identity_version", 0):
                pending.pop(key)
                continue
            desired = task["value"]
            old = row.observed.get(key, {})
            if old.get("version") != task["version"]:
                old = {}
            row.attempted_at = datetime.utcnow()
            try:
                if key == "trakt":
                    await set_trakt(db, target, media, desired)
                else:
                    await require_stream_reconciliation(db, target)
                    if target.type == "stremio":
                        await set_love(target, media, desired, old.get("cid"))
                        old = dict(cid=old.get("cid") or media.imdb_id, kind=media.media_type.value)
                    else:
                        from core.server_personal import set_favorite
                        await set_favorite(target, media, desired)
            except Exception as error:
                pending[key] = dict(task, error=type(error).__name__)
                continue
            row.observed = {**row.observed, key: dict(old, value=desired, version=task["version"])}
            pending.pop(key)
        row.pending = pending
    await db.commit()

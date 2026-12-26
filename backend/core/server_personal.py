"""Personal Jellyfin playlist, server favorite and resume adapters."""
import asyncio
from collections import defaultdict
from datetime import datetime

from core.url_validator import service_async_client
from sqlalchemy import select

from core import jellyfin, plex, catalog_import
from core.http_tls import default_verification
from models import Collection, CollectionFile
from models.base import MediaType

_locks = defaultdict(asyncio.Lock)


async def request(conn, method, path, *, params=None, body=None, legacy=None):
    async with service_async_client(timeout=20, verify=default_verification(),
                                 headers=jellyfin._auth_headers(conn.token)) as client:
        response = await client.request(method, f"{conn.url.rstrip('/')}/{path}", params=params, json=body)
        if legacy and response.status_code in (404, 405):
            response = await client.request(method, f"{conn.url.rstrip('/')}/{legacy}", json=body)
        if not response.is_success:
            raise RuntimeError(f"Media server returned HTTP {response.status_code}")
        return response.json() if response.content else None


async def pages(conn, path, **params):
    rows = []
    while True:
        page = await request(conn, 'GET', path, params={
            **params, "UserId": conn.server_user_id, "StartIndex": len(rows),
            "Limit": 200, "Fields": "ProviderIds", "EnableImages": "false"})
        batch = page.get("Items")
        total = page.get("TotalRecordCount")
        if not isinstance(batch, list) or not isinstance(total, int) or any(not r.get("Id") for r in batch):
            raise ValueError("Incomplete Jellyfin result")
        rows.extend(batch)
        if len(rows) == total:
            return rows
        if not batch or len(rows) > total:
            raise ValueError("Jellyfin result changed during pagination")


async def playlist(conn):
    # The shares endpoint is owner-only. A user-scoped listing alone includes
    # playlists shared by other people. Never modify those or public playlists.
    me = await request(conn, "GET", "Users/Me")
    if me["Id"].replace("-", "").lower() != conn.server_user_id.replace("-", "").lower():
        raise ValueError("Sign in as the Jellyfin playlist owner")
    candidates = [r for r in await pages(conn, "Items", Recursive=True, IncludeItemTypes="Playlist",
                                        SearchTerm="Library") if r.get("Name") == "Library"]
    if len(candidates) > 1:
        raise ValueError("Multiple Jellyfin playlists named Library")
    if candidates:
        pid = candidates[0]["Id"]
    else:
        created = await request(conn, "POST", "Playlists", body={
            "Name": "Library", "UserId": conn.server_user_id, "MediaType": "Video",
            "IsPublic": False, "Ids": []})
        pid = created["Id"]
    details = await request(conn, "GET", f"Playlists/{pid}")
    shares = await request(conn, "GET", f"Playlists/{pid}/Users")
    if details.get("OpenAccess", details.get("IsPublic")) is not False or shares != []:
        raise ValueError("Jellyfin Library must be private and unshared")
    return pid


async def lookup(conn, kind, tmdb_id):
    if not tmdb_id:
        raise ValueError("Missing TMDB identity")
    # Some servers ignore AnyProviderIdEquals. Verify the item's actual ID.
    rows = await pages(conn, "Items", Recursive=True, IncludeItemTypes=kind,
                       AnyProviderIdEquals=f"Tmdb.{tmdb_id}")
    match = next((r for r in rows if jellyfin.get_jellyfin_tmdb_id(r.get("ProviderIds") or {}) == tmdb_id), None)
    if not match:
        raise ValueError("Title unavailable on this server")
    return match["Id"]


async def title_key(row, conn):
    if row["Type"] == "Episode":
        series_id = row.get("SeriesId")
        if not series_id:
            raise ValueError("Missing playlist series")
        row = await request(conn, "GET", f"Users/{conn.server_user_id}/Items/{series_id}")
    if row["Type"] not in ("Movie", "Series"):
        return None
    tid = jellyfin.get_jellyfin_tmdb_id(row.get("ProviderIds") or {})
    if not tid:
        raise ValueError("Missing playlist provider identity")
    return row["Type"], tid


async def playlist_rows(conn, pid):
    rows = await pages(conn, f"Playlists/{pid}/Items")
    series = {}
    grouped = defaultdict(list)
    for row in rows:
        series_id = row.get("SeriesId") if row["Type"] == "Episode" else None
        key = series.get(series_id) or await title_key(row, conn)
        if key:
            grouped[key].append(row)
            if series_id:
                series[series_id] = key
    return grouped


async def write_library(conn, media, desired):
    key = (media.media_type.value.title(), media.tmdb_id)
    async with _locks[conn.id]:
        pid = await playlist(conn)
        matches = (await playlist_rows(conn, pid)).get(key, [])
        if bool(matches) != desired:
            if desired:
                sid = await lookup(conn, *key)
                await request(conn, "POST", f"Playlists/{pid}/Items",
                              params={"Ids": sid, "UserId": conn.server_user_id})
            else:
                ids = [row["PlaylistItemId"] for row in matches]
                if not all(ids):
                    raise ValueError("Missing playlist entry identity")
                for offset in range(0, len(ids), 80):
                    await request(conn, "DELETE", f"Playlists/{pid}/Items",
                                  params={"EntryIds": ",".join(ids[offset:offset+80])})
            matches = (await playlist_rows(conn, pid)).get(key, [])
            if bool(matches) != desired:
                raise RuntimeError("Playlist change not confirmed")
        return (matches[0].get("SeriesId") or matches[0]["Id"]) if matches else None


async def resolve_title(db, key, row, api_key):
    kind, tid = key
    creator = catalog_import.get_or_create_movie_media if kind == "Movie" else catalog_import.get_or_create_series_media
    return await creator(db, tid, row.get("SeriesName") or row.get("Name") or str(tid), api_key)


async def import_progress(db, user_id, media_id, item, provider, watched_at=None):
    value = progress(item, provider)
    if not value:
        return
    seconds, percent = value
    from models import PlaybackProgress
    row = await db.scalar(select(PlaybackProgress).where(
        PlaybackProgress.user_id == user_id, PlaybackProgress.media_id == media_id))
    if row and row.updated_at and watched_at and row.updated_at >= watched_at:
        return
    # An undated echo of the same resume must not advance the playback
    # clock past a completion still in transit from a slower provider.
    if (row and not watched_at and 5 <= percent < 90 and row.progress_seconds == seconds
            and abs(row.progress_percent - percent / 100) < 1e-6):
        return
    now = watched_at or datetime.utcnow()
    if percent >= 90 or percent < 5:
        if row:
            await db.delete(row)
        return
    if row is None:
        db.add(PlaybackProgress(user_id=user_id, media_id=media_id,
                                progress_percent=percent / 100, progress_seconds=seconds,
                                updated_at=now))
    else:
        row.progress_percent = percent / 100
        row.progress_seconds = seconds
        row.updated_at = now


async def pull_personal(db, conn, api_key, stats):
    from core.streaming_library import _record_membership
    from core.favorite_sync import observe
    if conn.type in ("jellyfin", "emby") and conn.sync_collection:
        async with _locks[conn.id]:
            rows = await playlist_rows(conn, await playlist(conn))
        current = {}
        for key, items in rows.items():
            media = await resolve_title(db, key, items[0], api_key)
            current[media.id] = items[0].get("SeriesId") or items[0]["Id"]
        previous = dict((await db.execute(select(Collection.media_id, CollectionFile.source_id)
            .join(CollectionFile, CollectionFile.collection_id == Collection.id)
            .where(Collection.user_id == conn.user_id, CollectionFile.connection_id == conn.id,
                   CollectionFile.library_member.is_(True)))).all())
        for mid in sorted(current.keys() | previous.keys()):
            if current.get(mid) != previous.get(mid):
                await _record_membership(db, conn.user_id, mid, conn, current.get(mid), mid in current)
        stats["library"] = len(current)
    if getattr(conn, "sync_favorites", False):
        rows = await pages(conn, f"Users/{conn.server_user_id}/Items", Recursive=True,
                           IncludeItemTypes="Movie,Series", Filters="IsFavorite", EnableUserData=True)
        values = {}
        for row in rows:
            if (row.get("UserData") or {}).get("IsFavorite") is not True:
                raise ValueError("Unverified favorites response")
            media = await resolve_title(db, await title_key(row, conn), row, api_key)
            values[media.id] = True
        stats["favorites"] = len(values)
        await observe(db, conn.user_id, conn, values, complete=True)


async def set_favorite(conn, media, desired):
    sid = await lookup(conn, media.media_type.value.title(), media.tmdb_id)
    await request(conn, "POST" if desired else "DELETE", f"UserFavoriteItems/{sid}",
        params={"UserId": conn.server_user_id}, legacy=f"Users/{conn.server_user_id}/FavoriteItems/{sid}")
    # Emby/Jellyfin return UserItemDataDto for POST and may return an empty
    # body for DELETE. Confirm both mutations through the user item endpoint.
    confirmed = (await request(conn, "GET", f"Users/{conn.server_user_id}/Items/{sid}")).get("UserData") or {}
    if confirmed.get("IsFavorite") is not desired:
        raise RuntimeError("Favorite change not confirmed")


def progress(item, provider):
    if provider == "plex":
        position, duration = item.get("viewOffset"), item.get("duration")
    else:
        position = ((item.get("UserData") or {}).get("PlaybackPositionTicks") or 0) // 10000
        duration = (item.get("RunTimeTicks") or 0) // 10000
    if position and duration and 0 < int(position) < int(duration):
        return int(position) // 1000, 100 * int(position) / int(duration)
    return None


async def push_progress(conn, media, record):
    ms = int(record["position"])
    if ms <= 1 or record.get("synthetic_resume"):
        return
    episode = record.get("season") is not None or media.media_type == MediaType.episode
    if episode and (record.get("season") is None or record.get("episode") is None):
        raise ValueError("Missing episode number")
    if conn.type == "plex":
        args = conn.url, conn.token, media.tmdb_id
        item = (await plex.find_episode_by_ids(*args, record["season"], record["episode"]) if episode
                else await plex.find_movie_by_tmdb_id(*args))
        if not item:
            raise ValueError("Missing Plex item")
        sid = item["ratingKey"]
        async with service_async_client(timeout=15, verify=default_verification()) as client:
            response = await client.get(f"{conn.url.rstrip('/')}/:/progress",
                headers={"X-Plex-Token": conn.token}, params={"key": sid, "time": ms,
                "identifier": "com.plexapp.plugins.library", "state": "stopped"})
            response.raise_for_status()
        actual = (await plex.get_item(conn.url, conn.token, sid) or {}).get("viewOffset")
    else:
        uid = conn.server_user_id
        sid = await lookup(conn, "Series" if episode else "Movie", media.tmdb_id)
        if episode:
            item = await jellyfin.find_episode_in_series(conn.url, conn.token, sid,
                record["season"], record["episode"], user_id=uid)
            if not item:
                raise ValueError("Missing server episode")
            sid = item["Id"]
        path = f"Users/{uid}/Items/{sid}"
        user_data = (await request(conn, "GET", path))["UserData"]
        await request(conn, "POST", f"UserItems/{sid}/UserData", params={"userId": uid},
                      body={**user_data, "PlaybackPositionTicks": ms * 10000}, legacy=f"{path}/UserData")
        actual = (await request(conn, "GET", path))["UserData"]["PlaybackPositionTicks"] // 10000
    if actual is None or abs(int(actual) - ms) >= 1000:
        raise RuntimeError("Progress change not confirmed")

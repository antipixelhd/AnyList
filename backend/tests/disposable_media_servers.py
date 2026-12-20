"""Optional real-server checks, loaded only by the dedicated provider runner."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

import httpx
from sqlalchemy import select

from core import emby, jellyfin, server_personal, favorite_sync, streaming_library
from models import PlaybackProgress, Rating
from models.tracking import MediaFavorite
from test_media_provider_matrix import MatrixCase, TMDB, IMDB

IMAGES = {"jellyfin": "jellyfin/jellyfin:10.11.6", "emby": "emby/embyserver:4.9.3.0"}
UNVERIFIED = []


def launch(provider):
    with tempfile.TemporaryDirectory() as tmp:
        movie = Path(tmp) / "Matrix Fixture (2020)"
        movie.mkdir()
        (movie / "movie.nfo").write_text(
            f"<movie><title>Matrix Fixture</title><year>2020</year><tmdbid>{TMDB}</tmdbid>"
            f'<uniqueid type="tmdb" default="true">{TMDB}</uniqueid><imdbid>{IMDB}</imdbid></movie>',
            encoding="utf-8",
        )
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=black:s=128x72:r=1:d=1200",
                "-c:v",
                "mpeg4",
                str(movie / (movie.name + ".mkv")),
            ],
            check=True,
        )
        container = subprocess.check_output(
            ["docker", "create", "--rm", "--publish", "127.0.0.1::8096", IMAGES[provider]], text=True
        ).strip()
        try:
            subprocess.run(["docker", "cp", tmp + "/.", container + ":/fixtures"], check=True)
            subprocess.run(["docker", "start", container], check=True, stdout=subprocess.DEVNULL)
            port = subprocess.check_output(["docker", "port", container, "8096/tcp"], text=True)
            return container, f"http://127.0.0.1:{int(port.strip().split(':')[-1])}"
        except BaseException:
            stop(container)
            raise


def stop(container):
    subprocess.run(["docker", "rm", "-f", "-v", container], check=True, stdout=subprocess.DEVNULL)


async def initialize(client, provider):
    for _ in range(120):
        try:
            response = await client.get("/System/Info/Public")
            if response.status_code == 200 and (
                provider == "emby" or response.json().get("StartupWizardCompleted") is False
            ):
                break
        except httpx.TransportError:
            pass
        await asyncio.sleep(1)
    else:
        raise TimeoutError(f"{provider} did not start in setup mode")

    async def call(method, path, **kwargs):
        response = await client.request(method, path, **kwargs)
        if not response.is_success:
            raise RuntimeError(f"{provider} {method} {path} returned {response.status_code}")
        return response.json() if response.content else {}

    password = secrets.token_hex(18)
    await call(
        "POST",
        "/Startup/Configuration",
        json={"UICulture": "en-US", "MetadataCountryCode": "US", "PreferredMetadataLanguage": "en"},
    )
    await call("GET", "/Startup/User")
    await call("POST", "/Startup/User", json={"Name": "fixture", "Password": password})
    await call("POST", "/Startup/Complete", json={})
    auth = await call("POST", "/Users/AuthenticateByName", json={"Username": "fixture", "Pw": password})
    uid, token = auth["User"]["Id"], auth["AccessToken"]
    client.headers["X-Emby-Token"] = token
    options = {
        "PathInfos": [{"Path": "/fixtures"}],
        "EnableRealtimeMonitor": False,
        "TypeOptions": [{"Type": "Movie", "MetadataFetchers": [], "ImageFetchers": []}],
    }
    await call(
        "POST",
        "/Library/VirtualFolders",
        params={"name": "Fixtures", "collectionType": "movies", "refreshLibrary": "true"},
        json={"LibraryOptions": options},
    )
    for _ in range(90):
        rows = (
            await call(
                "GET",
                f"/Users/{uid}/Items",
                params={"Recursive": "true", "IncludeItemTypes": "Movie", "Fields": "ProviderIds"},
            )
        )["Items"]
        if rows and rows[0].get("ProviderIds", {}).get("Tmdb") == str(TMDB):
            return uid, token, rows[0]["Id"]
        await asyncio.sleep(1)
    raise TimeoutError(f"{provider} did not index the local NFO fixture")


@asynccontextmanager
async def server(provider):
    container, url = await asyncio.to_thread(launch, provider)
    try:
        headers = {
            "X-Emby-Authorization": 'MediaBrowser Client="AnyList", Device="Lab", DeviceId="matrix", Version="1"'
        }
        async with httpx.AsyncClient(base_url=url, headers=headers, trust_env=False, timeout=15) as client:
            uid, token, item = await initialize(client, provider)
            yield url, uid, token, item, client
    finally:
        await asyncio.to_thread(stop, container)


class LocalServers(MatrixCase, unittest.IsolatedAsyncioTestCase):
    async def test_real_jellyfin(self):
        await self.exercise("jellyfin")

    async def test_real_emby(self):
        await self.exercise("emby")

    async def exercise(self, provider):
        async with server(provider) as (url, uid, token, sid, client):
            adapter = emby if provider == "emby" else jellyfin
            conn = await self.connect(provider, url=url, server_user_id=uid, token=token)
            self.assertTrue(await jellyfin.validate_connection(url, token, uid))

            async def data():
                response = await client.get(f"/Users/{uid}/Items/{sid}")
                return response.raise_for_status().json()["UserData"]

            async def resume():
                response = await client.get(f"/Users/{uid}/Items/Resume", params={"MediaTypes": "Video"})
                return {row["Id"] for row in response.raise_for_status().json()["Items"]}

            self.assertNotIn(sid, await resume())
            await server_personal.push_progress(conn, self.movie, {"position": 300000})
            self.assertEqual((await data())["PlaybackPositionTicks"], 3000000000)
            self.assertIn(sid, await resume())
            await self.pull(conn)
            progress = await self.db.scalar(
                select(PlaybackProgress).filter_by(user_id=self.uid, media_id=self.movie.id)
            )
            self.assertEqual(progress.progress_seconds, 300)
            for desired in (True, False):
                await favorite_sync.set_local(self.db, self.uid, self.movie.id, desired)
                await favorite_sync.local_edit(self.db, self.uid, self.movie.id, desired)
                await self.db.commit()
                await favorite_sync.dispatch(self.db, self.uid)
                self.assertIs((await data())["IsFavorite"], desired)
                self.assertEqual(bool(await self.db.get(MediaFavorite, (self.uid, self.movie.id))), desired)
                if provider == "jellyfin":
                    await streaming_library.set_library_intent(self.db, self.uid, self.movie.id, desired)
                    await streaming_library.dispatch_library_deliveries(self.db, self.uid, self.movie.id)
                    pid = await server_personal.playlist(conn)
                    rows = await server_personal.playlist_rows(conn, pid)
                    self.assertEqual(("Movie", TMDB) in rows, desired)
            with self.subTest(feature="ratings"):
                self.assertTrue(await adapter.set_rating(url, token, uid, sid, 8.0))
                score = (await data()).get("Rating")
                if provider == "emby" and score is None:
                    UNVERIFIED.append("Emby 4.9.3.0 accepted 8/10 but returned no user rating")
                else:
                    self.assertEqual(score, 8.0)
                self.assertIn(sid, await resume())
            self.assertTrue(await adapter.mark_watched(url, token, uid, sid))
            self.assertTrue((await data())["Played"])
            self.assertNotIn(sid, await resume())
            await self.pull(conn)
            if provider == "jellyfin":
                self.assertEqual(
                    await self.db.scalar(
                        select(Rating.rating).filter_by(user_id=self.uid, media_id=self.movie.id)
                    ),
                    8.0,
                )
            from models import WatchEvent

            self.assertIsNotNone(
                await self.db.scalar(
                    select(WatchEvent).filter_by(user_id=self.uid, media_id=self.movie.id, completed=True)
                )
            )
            self.assertTrue(await jellyfin.mark_unwatched(url, token, uid, sid))
            self.assertFalse((await data())["Played"])

    async def test_jellyfin_to_anylist_to_emby_and_back(self):
        from models import Collection, CollectionFile, WatchEvent
        from models.base import CollectionSource

        async with server("jellyfin") as jf, server("emby") as em:
            source = await self.connect(
                "jellyfin", url=jf[0], server_user_id=jf[1], token=jf[2], sync_favorites=True
            )
            dest = await self.connect(
                "emby", url=em[0], server_user_id=em[1], token=em[2], sync_favorites=True
            )
            # Map an existing server file without making it a personal Library member.
            container = Collection(user_id=self.uid, media_id=self.movie.id)
            self.db.add(container)
            await self.db.flush()
            self.db.add(
                CollectionFile(
                    collection_id=container.id,
                    source=CollectionSource.emby,
                    source_id=em[3],
                    connection_id=dest.id,
                    library_member=False,
                )
            )
            await self.db.commit()

            async def read(connection):
                _, uid, _, sid, client = connection
                return (await client.get(f"/Users/{uid}/Items/{sid}")).raise_for_status().json()["UserData"]

            self.assertFalse((await read(em))["Played"])
            await server_personal.set_favorite(source, self.movie, True)
            watched = datetime(2025, 1, 2, 3, 4, 5)
            self.assertTrue(await jellyfin.mark_watched(jf[0], jf[2], jf[1], jf[3], played_at=watched))
            await self.pull(source)
            self.assertEqual(
                await self.db.scalar(
                    select(WatchEvent.watched_at).filter_by(
                        user_id=self.uid, media_id=self.movie.id, completed=True
                    )
                ),
                watched,
            )
            await favorite_sync.dispatch(self.db, self.uid)
            self.assertIsNotNone(await self.db.get(MediaFavorite, (self.uid, self.movie.id)))
            for remote in (jf, em):
                state = await read(remote)
                self.assertTrue(state["IsFavorite"])
                self.assertTrue(state["Played"])
                self.assertEqual(state["PlayCount"], 1)
                self.assertEqual(state["LastPlayedDate"][:19], watched.isoformat())
            await self.pull(dest)
            await self.pull(source)
            events = await self.db.scalars(
                select(WatchEvent).filter_by(user_id=self.uid, media_id=self.movie.id, completed=True)
            )
            self.assertEqual(len(events.all()), 1)
            for remote in (jf, em):
                self.assertEqual((await read(remote))["PlayCount"], 1)

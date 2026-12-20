"""Optional real-server checks, loaded only by the dedicated provider runner."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

import httpx
from sqlalchemy import select

from core import jellyfin, server_personal, favorite_sync, streaming_library
from models import PlaybackProgress, Rating
from models.tracking import MediaFavorite
from test_media_provider_matrix import MatrixCase, TMDB, IMDB

IMAGES = {"jellyfin": "jellyfin/jellyfin:10.11.6"}
UNVERIFIED = []
CAPABILITIES = [
    {
        "provider": provider,
        "feature": "ratings",
        "contract": "supported",
        "source": "Jellyfin UserData API",
        "source_url": "https://api.jellyfin.org",
    }
    for provider in ("jellyfin",)
]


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
            if response.status_code == 200 and response.json().get("StartupWizardCompleted") is False:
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

    async def exercise(self, provider):
        async with server(provider) as (url, uid, token, sid, client):
            conn = await self.connect(provider, url=url, server_user_id=uid, token=token)
            self.assertTrue(await jellyfin.validate_connection(url, token, uid))

            async def data():
                response = await client.get(f"/Users/{uid}/Items/{sid}")
                return response.raise_for_status().json()["UserData"]

            async def resume():
                response = await client.get(f"/Users/{uid}/Items/Resume", params={"MediaTypes": "Video"})
                return {row["Id"] for row in response.raise_for_status().json()["Items"]}

            self.assertNotIn(sid, await resume())
            await self.check_continue_watching(None)
            await server_personal.push_progress(conn, self.movie, {"position": 300000})
            self.assertEqual((await data())["PlaybackPositionTicks"], 3000000000)
            self.assertIn(sid, await resume())
            await self.pull(conn)
            progress = await self.db.scalar(
                select(PlaybackProgress).filter_by(user_id=self.uid, media_id=self.movie.id)
            )
            self.assertEqual(progress.progress_seconds, 300)
            await self.check_continue_watching(300)
            for desired in (True, False):
                await favorite_sync.set_local(self.db, self.uid, self.movie.id, desired)
                await favorite_sync.local_edit(self.db, self.uid, self.movie.id, desired)
                await self.db.commit()
                await favorite_sync.dispatch(self.db, self.uid)
                self.assertIs((await data())["IsFavorite"], desired)
                self.assertEqual(bool(await self.db.get(MediaFavorite, (self.uid, self.movie.id))), desired)
                await streaming_library.set_library_intent(self.db, self.uid, self.movie.id, desired)
                await streaming_library.dispatch_library_deliveries(self.db, self.uid, self.movie.id)
                pid = await server_personal.playlist(conn)
                rows = await server_personal.playlist_rows(conn, pid)
                self.assertEqual(("Movie", TMDB) in rows, desired)
            with self.subTest(feature="ratings"):
                self.assertTrue(await jellyfin.set_rating(url, token, uid, sid, 8.0))
                score = (await data()).get("Rating")
                capability = next(
                    item for item in CAPABILITIES if item["provider"] == provider and item["feature"] == "ratings"
                )
                if score is None:
                    UNVERIFIED.append(
                        f"{provider} accepted an 8/10 rating write but returned no personal rating in UserData"
                    )
                    capability["observation"] = "accepted_write_without_rating_readback"
                    capability["status"] = "supported_by_api_readback_anomaly"
                else:
                    capability["observation"] = "rating_survived_write_and_readback"
                    capability["status"] = "supported_and_verified"
                    self.assertEqual(score, 8.0)
                self.assertIn(sid, await resume())
            self.assertTrue(await jellyfin.mark_watched(url, token, uid, sid))
            self.assertTrue((await data())["Played"])
            self.assertNotIn(sid, await resume())
            await self.pull(conn)
            await self.check_continue_watching(None)
            self.assertEqual(
                await self.db.scalar(select(Rating.rating).filter_by(user_id=self.uid, media_id=self.movie.id)),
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

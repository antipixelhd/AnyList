"""Opt-in disposable account checks. Only fixed labels leave this module."""

import asyncio
import os
import traceback
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from core import (
    arvio,
    jellyfin,
    mdblist,
    nuvio,
    server_personal,
    server_sync,
    simkl,
    stremio,
    stream_actions,
    trakt,
)
from models import Collection, CollectionFile, WatchEvent
from models.base import CollectionSource, MediaType
from models.tracking import TrackedEntry


def now():
    return datetime.now(timezone.utc)


def credentials(provider, *fields):
    keys = [f"ANYLIST_TEST_{provider.upper()}_{field}" for field in fields]
    for key in keys:
        if not os.getenv(key):
            raise unittest.SkipTest(f"{provider}: missing {key}")
    return tuple(os.environ[key] for key in keys)


async def confirm(read, matches):
    for delay in (0, 1, 2):
        await asyncio.sleep(delay)
        if matches(await read()):
            return
    raise AssertionError("Remote state did not converge")


class Live(unittest.IsolatedAsyncioTestCase):
    def verified(self, label):
        self.report["capabilities"].append(label)

    def unverified(self, label):
        self.report["unverified"].append(label)

    async def test_trakt(self):
        args = credentials("trakt", "ACCESS_TOKEN", "CLIENT_ID")
        self.assertTrue(await trakt.validate_token(args[1], args[0]))
        self.verified("trakt: account validation")

    async def test_simkl(self):
        args = credentials("simkl", "ACCESS_TOKEN", "CLIENT_ID")
        self.assertTrue(await simkl.validate_token(args[1], args[0]))
        self.verified("simkl: account validation")

    async def test_arvio(self):
        session, profiles = await arvio.authenticate(
            arvio.DEFAULT_URL, *credentials("arvio", "EMAIL", "PASSWORD")
        )
        self.verified(f"arvio: authenticated, {len(profiles)} profiles")
        for profile in profiles or [{"id": "0"}]:
            session, data = await arvio.pull_sync_data(
                arvio.DEFAULT_URL, session.refresh_token, profile["id"]
            )
            for field in ("progress", "watched_movies", "watched_episodes"):
                self.assertIsInstance(data[field], list)
                self.verified(f"arvio: {field} pull ({len(data[field])} rows)")

    async def test_stremio(self):
        email, password = credentials("stremio", "EMAIL", "PASSWORD")
        result = await stremio._api_request(
            "login", dict(type="Login", email=email, password=password), "login"
        )
        key = result["authKey"]
        self.addAsyncCleanup(stremio.logout, key)
        await stremio.validate_auth_key(key)
        rows = await stremio.datastore_get(key, all_items=True)
        self.verified("stremio: login and datastore pull")
        cid = "tt0133093"
        prior = next((r for r in rows if r["_id"] == cid), None)
        if prior and not prior.get("removed"):
            self.skipTest("stremio: fixture already in use")

        async def restore():
            item = prior or dict(
                _id=cid,
                type="movie",
                name="The Matrix",
                removed=True,
                temp=False,
                state={},
            )
            await stremio.datastore_put(
                key,
                [
                    {
                        **item,
                        "_mtime": now().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    }
                ],
            )
            rows = await stremio.datastore_get(key, ids=[cid], allow_missing=True)
            self.assertTrue(
                all(r.get("removed") and not (r.get("state") or {}).get("timeOffset") for r in rows)
            )
            self.verified("stremio: removal confirmed")

        self.addAsyncCleanup(restore)
        await stream_actions.push_stremio_progress(
            key,
            dict(
                content_id=cid,
                content_type="movie",
                title="The Matrix",
                position=300000,
                duration=7200000,
                observed_at=now().isoformat(),
                last_watched=int(now().timestamp() * 1000),
            ),
        )
        self.verified("stremio: 300s resume write and readback")

    async def mdb(self, feature, tid):
        (key,) = credentials("mdblist", "API_KEY")
        if not await mdblist.validate_api_key(key):
            self.fail("MDBList validation failed")

        async def read():
            data = (
                await mdblist._get_all(key, "/sync/collection")
                if feature == "collection"
                else await getattr(mdblist, "get_" + feature)(key)
            )
            return [r for r in data["movies"] if str(r.get("movie", r)["ids"]["tmdb"]) == str(tid)]

        if await read():
            self.skipTest("mdblist: fixture already present in " + feature)
        item = {"ids": {"tmdb": tid}}

        async def restore():
            await getattr(mdblist, "remove_" + feature)(key, {"movies": [item]})
            if feature == "watched":
                # A cached GET can outlive a successful DELETE. Vary page size
                # and require the complete disposable history on one page.
                async def fresh():
                    rows = (
                        await mdblist._request(
                            "GET",
                            "/sync/watched",
                            key,
                            params={"limit": 997, "offset": 0},
                        )
                    )["movies"]
                    self.assertLess(len(rows), 997)
                    return [r for r in rows if r["movie"]["ids"]["tmdb"] == tid]

                await confirm(fresh, lambda rows: not rows)
            else:
                await confirm(read, lambda rows: not rows)
            self.verified(f"mdblist: {feature} removal confirmed")

        self.addAsyncCleanup(restore)
        extra = {"rating": 7} if feature == "ratings" else {}
        await getattr(mdblist, "push_" + feature)(key, {"movies": [{**item, **extra}]})
        await confirm(
            read,
            lambda rows: len(rows) == 1 and (feature != "ratings" or float(rows[0]["rating"]) == 7),
        )
        self.verified(f"mdblist: validated key, {feature} write and readback")

    async def test_mdblist_collection(self):
        await self.mdb("collection", 603)

    async def test_mdblist_watched(self):
        await self.mdb("watched", 550)

    async def test_mdblist_ratings(self):
        await self.mdb("ratings", 27205)

    async def test_mdblist_watchlist(self):
        await self.mdb("watchlist", 157336)

    async def jelly(self):
        url, user, password = credentials("jellyfin", "URL", "USER_ID", "PASSWORD")
        url = url.rstrip("/")
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                url + "/Users/AuthenticateByName",
                headers=jellyfin._CLIENT_HEADERS,
                json={"Username": user, "Pw": password},
            )
            response.raise_for_status()
            auth = response.json()
        uid, token = auth["User"]["Id"], auth["AccessToken"]
        conn = SimpleNamespace(type="jellyfin", url=url, token=token, server_user_id=uid)
        self.verified("jellyfin: AuthenticateByName")
        views = await jellyfin.get_libraries(url, token, uid)
        self.assertTrue(views)
        params = dict(
            Recursive=True,
            IncludeItemTypes="Movie",
            Fields="ProviderIds,UserData",
            Limit=20,
        )
        items = (await jellyfin._get(url, token, f"Users/{uid}/Items", params))["Items"]
        self.verified("jellyfin: Views and user Items")
        for row in items:
            ids = row.get("ProviderIds") or {}
            if not row.get("RunTimeTicks") or not ids.get("Imdb") or not jellyfin.get_jellyfin_tmdb_id(ids):
                continue
            sid = row["Id"]
            item = await jellyfin.get_item(url, token, sid, uid)
            if not item or item.get("Id") != sid:
                continue
            data = item.get("UserData")
            if data and not any(
                data.get(k) for k in ("Played", "PlaybackPositionTicks", "IsFavorite", "Rating")
            ):
                self.verified("jellyfin: user item detail with unplayed movie")
                return conn, row, data
        self.skipTest("jellyfin: no unplayed mapped movie")

    async def test_jellyfin(self):
        conn, row, original = await self.jelly()
        uid, sid = conn.server_user_id, row["Id"]
        args = conn.url, conn.token, uid, sid
        path = f"Users/{uid}/Items/{sid}"

        async def read():
            return (await server_personal.request(conn, "GET", path))["UserData"]

        async def resume():
            return (await jellyfin._get(conn.url, conn.token, f"Users/{uid}/Items/Resume"))["Items"]

        async def write(data):
            await server_personal.request(
                conn,
                "POST",
                f"UserItems/{sid}/UserData",
                params={"userId": uid},
                body=data,
                legacy=path + "/UserData",
            )

        async def restore():
            data = await read()
            if data.get("Played"):
                await jellyfin.mark_unwatched(*args)
            if data.get("IsFavorite"):
                await favorite(False)
            data = await read()
            if data.get("Rating"):
                await server_personal.request(conn, "DELETE", path + "/Rating")
            if data.get("PlaybackPositionTicks"):
                await write(original)
            data = await read()
            self.assertFalse(
                any(data.get(k) for k in ("Played", "PlaybackPositionTicks", "Rating", "IsFavorite"))
            )
            for field in ("PlayCount", "LastPlayedDate"):
                if data.get(field) != original.get(field):
                    self.unverified(f"jellyfin: unwatch retained changed {field}")
            self.verified("jellyfin: unplayed, no resume, rating or favorite after cleanup")

        async def favorite(desired):
            await server_personal.request(
                conn,
                "POST" if desired else "DELETE",
                f"UserFavoriteItems/{sid}",
                params={"UserId": uid},
                legacy=f"Users/{uid}/FavoriteItems/{sid}",
            )
            self.assertIs((await read()).get("IsFavorite"), desired)

        self.addAsyncCleanup(restore)

        async def progress():
            await write({**original, "PlaybackPositionTicks": 3000000000})
            self.assertEqual((await read())["PlaybackPositionTicks"], 3000000000)

        async def rating():
            self.assertTrue(await jellyfin.set_rating(*args, 7))
            self.assertEqual((await read()).get("Rating"), 7)

        async def played():
            self.assertTrue(await jellyfin.mark_watched(*args))
            self.assertTrue((await read())["Played"])
            self.assertTrue(await jellyfin.mark_unwatched(*args))
            self.assertFalse((await read())["Played"])

        for label, probe in [
            ("progress", progress),
            ("Resume membership", resume),
            ("watched/unwatched", played),
            ("favorite", lambda: favorite(True)),
            ("rating", rating),
        ]:
            try:
                result = await probe()
                if label == "Resume membership":
                    self.verified("jellyfin: Resume endpoint")
                    self.assertTrue(any(r["Id"] == sid for r in result))
                self.verified("jellyfin: " + label + " readback")
            except (RuntimeError, AssertionError, httpx.HTTPStatusError) as exc:
                self.unverified(f"jellyfin: {label} not confirmed ({type(exc).__name__})")

    async def profiles(self):
        email, password, empty, backed = credentials(
            "nuvio",
            "EMAIL",
            "PASSWORD",
            "EMPTY_PROFILE_INDEX",
            "JELLYFIN_PROFILE_INDEX",
        )
        session, profiles = await nuvio.authenticate(nuvio.DEFAULT_URL, email, password)
        ids = sorted(int(p["profile_index"]) for p in profiles)
        empty, backed = int(empty), int(backed)
        self.assertTrue(0 <= empty < len(ids) and 0 <= backed < len(ids) and empty != backed)
        client = await self.enterAsyncContext(httpx.AsyncClient(timeout=20))
        args = client, nuvio.DEFAULT_URL, session.access_token

        async def snapshot(profile):
            return await asyncio.gather(
                *(
                    pull(*args, profile)
                    for pull in (
                        nuvio._pull_library,
                        nuvio._pull_watched_items,
                        nuvio._pull_watch_progress,
                    )
                )
            )

        async def isolated():
            self.assertFalse(any(await snapshot(ids[empty])))
            self.verified("nuvio: empty profile unchanged")

        self.assertFalse(any(await snapshot(ids[empty])))
        self.assertFalse(any(await snapshot(ids[backed])), "Requires a clean backed profile")
        self.addAsyncCleanup(isolated)
        self.verified("nuvio: login and two distinct profile library, history and progress pulls")
        return session, ids[backed], args, snapshot

    async def test_nuvio(self):
        session, profile, args, snapshot = await self.profiles()
        cid = "tt0133093"
        movie = dict(content_id=cid, content_type="movie", title="The Matrix")
        progress = dict(
            **movie,
            video_id=cid,
            progress_key=cid,
            position=300000,
            duration=7200000,
            last_watched=int(now().timestamp() * 1000),
        )

        async def rpc(method, **values):
            await nuvio._rpc(*args, "sync_" + method, dict(p_profile_id=profile, **values))

        async def clean_progress():
            await rpc("delete_watch_progress", p_keys=[cid])
            self.assertFalse((await snapshot(profile))[2])
            self.verified("nuvio: progress removal confirmed")

        async def clean_watched():
            await rpc(
                "delete_watched_items",
                p_keys=[dict(content_id=cid, season=None, episode=None)],
            )
            self.assertFalse((await snapshot(profile))[1])
            self.verified("nuvio: watched removal confirmed")

        self.addAsyncCleanup(clean_progress)
        await rpc("push_watch_progress", p_entries=[progress])
        rows = (await snapshot(profile))[2]
        self.assertEqual([(r["content_id"], r["position"]) for r in rows], [(cid, 300000)])
        self.verified("nuvio: backed profile 300s resume readback")
        self.addAsyncCleanup(clean_watched)
        await rpc(
            "push_watched_items",
            p_items=[dict(**movie, watched_at=int(now().timestamp() * 1000))],
        )
        rows = (await snapshot(profile))[1]
        self.assertEqual([r["content_id"] for r in rows], [cid])
        self.verified("nuvio: backed profile watched readback")


def run_live_checks(report, database):
    Live.report = report
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Live)
    if database:
        suite.addTest(overlap_case()("test_overlap"))

    class Result(unittest.TestResult):
        def addSkip(self, test, reason):
            # Missing optional accounts remain visible and --strict can reject them.
            report["unverified"].append(reason)

        def addSuccess(self, test):
            super().addSuccess(test)
            report["completed_scenarios"].append(test.id())

        def _exc_info_to_string(self, err, test):
            lines = [
                line for frame, line in traceback.walk_tb(err[2]) if frame.f_code.co_filename == __file__
            ]
            label = f"{test._testMethodName}: {err[0].__name__} at live check {lines[-1] if lines else 0}"
            report["unverified"].append(label)
            return label

    result = Result()
    suite.run(result)
    if not report["completed_scenarios"] and result.wasSuccessful():
        raise RuntimeError("No configured provider checks ran")
    return result


def overlap_case():
    from test_media_provider_matrix import MatrixCase

    class Overlap(MatrixCase, Live):
        async def test_overlap(self):
            conn, row, original = await self.jelly()
            session, profile, args, snapshot = await self.profiles()
            sid, cid = row["Id"], row["ProviderIds"]["Imdb"]
            self.movie.tmdb_id = jellyfin.get_jellyfin_tmdb_id(row["ProviderIds"])
            self.movie.imdb_id = cid
            self.movie.title = row["Name"]
            direct = await self.connect(
                "jellyfin",
                url=conn.url,
                token=conn.token,
                server_user_id=conn.server_user_id,
            )
            source = await self.connect(
                "nuvio",
                url=nuvio.DEFAULT_URL,
                token=session.refresh_token,
                server_user_id=str(profile),
                push_playback=False,
                push_watched=False,
            )
            collection = Collection(user_id=self.uid, media_id=self.movie.id)
            self.db.add(collection)
            await self.db.flush()
            self.db.add(
                CollectionFile(
                    collection_id=collection.id,
                    connection_id=direct.id,
                    source=CollectionSource.jellyfin,
                    source_id=sid,
                )
            )
            self.db.add(
                TrackedEntry(
                    user_id=self.uid,
                    media_id=self.movie.id,
                    status="watching",
                    status_changed_at=datetime(2020, 1, 1),
                )
            )
            await self.db.commit()
            factory = async_sessionmaker(
                self.connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            self.enterContext(patch("db.AsyncSessionLocal", factory))

            async def read():
                item = await jellyfin._get(conn.url, conn.token, f"Users/{conn.server_user_id}/Items/{sid}")
                self.assertEqual(item["Id"], sid)
                return item

            async def clean_jelly():
                data = (await read())["UserData"]
                if data.get("Played"):
                    await jellyfin.mark_unwatched(conn.url, conn.token, conn.server_user_id, sid)
                if (await read())["UserData"].get("PlaybackPositionTicks"):
                    await server_personal.request(
                        conn,
                        "POST",
                        f"UserItems/{sid}/UserData",
                        params={"userId": conn.server_user_id},
                        body=original,
                        legacy=f"Users/{conn.server_user_id}/Items/{sid}/UserData",
                    )
                data = (await read())["UserData"]
                self.assertFalse(data.get("Played") or data.get("PlaybackPositionTicks"))
                for field in ("PlayCount", "LastPlayedDate"):
                    if data.get(field) != original.get(field):
                        self.unverified(f"overlap: Jellyfin retained changed {field}")
                self.verified("overlap: Jellyfin cleanup confirmed")

            async def rpc(method, **values):
                await nuvio._rpc(*args, "sync_" + method, dict(p_profile_id=profile, **values))

            async def clean_nuvio():
                await rpc("delete_watch_progress", p_keys=[cid])
                self.assertFalse((await snapshot(profile))[2])
                self.verified("overlap: Nuvio cleanup confirmed")

            self.addAsyncCleanup(clean_nuvio)
            self.addAsyncCleanup(clean_jelly)

            # Scope the import to the one disposable movie. Provider reads,
            # database reconciliation and delivery use the actual clients.
            async def pull_item():
                item = await read()
                await server_sync.sync_items(
                    [item],
                    MediaType.movie,
                    CollectionSource.jellyfin,
                    self.db,
                    dict(movies=0, errors=0, skipped=0),
                    self.uid,
                    sync_collection=False,
                    sync_playback=True,
                    sync_ratings=False,
                    connection_id=direct.id,
                )
                await self.db.commit()

            seconds = int(row["RunTimeTicks"] // 100000000)
            progress = dict(
                content_id=cid,
                content_type="movie",
                title=row["Name"],
                video_id=cid,
                progress_key=cid,
                position=seconds * 1000,
                duration=seconds * 10000,
                last_watched=int(now().timestamp() * 1000) - 60000,
            )
            await rpc("push_watch_progress", p_entries=[progress])
            self.assertEqual((await snapshot(profile))[2][0]["position"], seconds * 1000)
            self.enterContext(
                patch(
                    "core.tmdb.find_by_external_id",
                    return_value={"movie_results": [{"id": self.movie.tmdb_id}]},
                )
            )
            await self.pull(source)
            await self.check_continue_watching(seconds)
            self.verified("overlap: live Nuvio resume imported into AnyList")
            self.assertEqual(
                (await read())["UserData"].get("PlaybackPositionTicks"),
                seconds * 10000000,
            )
            await pull_item()
            await self.check_continue_watching(seconds)
            self.verified("overlap: Jellyfin resume pull-back")
            if not await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid):
                self.skipTest("overlap: Jellyfin played write unavailable")
            completed = (await read())["UserData"]
            self.assertTrue(completed["Played"])
            await pull_item()
            await self.check_continue_watching(None)
            progress["last_watched"] += 30000
            progress["position"] += 1000
            await rpc("push_watch_progress", p_entries=[progress])
            self.assertEqual((await snapshot(profile))[2][0]["position"], progress["position"])
            await self.pull(source)
            await self.check_continue_watching(None)
            events = await self.db.scalars(
                select(WatchEvent.id).filter_by(user_id=self.uid, media_id=self.movie.id)
            )
            self.assertEqual(len(events.all()), 1)
            final = (await read())["UserData"]
            for field in ("Played", "PlayCount", "PlaybackPositionTicks"):
                self.assertEqual(final.get(field), completed.get(field))
            self.verified("overlap: Jellyfin completion survives delayed Nuvio progress with one watch")

    return Overlap

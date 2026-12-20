"""Provider readbacks against transaction-isolated AnyList data."""

import os
import unittest
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone
import httpx
from sqlalchemy import select, delete
from provider_remotes import IMDB, TMDB, Remotes

os.environ.setdefault("SECRET_KEY", "local-tests-only")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://127.0.0.1:1/anylist_test")

import test_tracking_api as fixture
from routers import webhooks
from core import watch_delivery
from routers.history import router as history_router
from core import (
    server_sync,
    stream_actions,
    streaming_library,
    favorite_sync,
    nuvio,
    stremio,
    plex,
    server_personal,
    trakt,
    simkl,
    mdblist,
    arvio,
)
from core.pull_propagation import propagate_cloud_pull, propagate_media_server_pull
from models import Collection, CollectionFile, Rating, WatchEvent, PlaybackProgress
from models.tracking import CloudBaseline, MediaFavorite, TrackedEntry, StreamAction
from models import MediaServerConnection, UserSettings
from models.base import CollectionSource
from models.sync import SyncJob, SyncStatus
from models.tracking import StreamBaseline
from sqlalchemy.ext.asyncio import async_sessionmaker


class MatrixCase:
    async def asyncSetUp(self):
        await fixture.TrackingApiTests.asyncSetUp(self)
        self.addAsyncCleanup(fixture.TrackingApiTests.asyncTearDown, self)
        self.app.include_router(history_router, prefix="/history")
        self.uid = self.owner.id
        self.movie.tmdb_id, self.movie.imdb_id = TMDB, IMDB
        self.settings = UserSettings(user_id=self.uid, tmdb_api_key="fixture")
        self.db.add(self.settings)
        await self.db.commit()

    async def check_continue_watching(self, expected_seconds):
        response = await self.client.get("/history/continue-watching")
        self.assertEqual(response.status_code, 200)
        positions = [
            item["progress_seconds"]
            for item in response.json()["continue_watching"]
            if item["media"]["id"] == self.movie.id
        ]
        self.assertEqual(positions, [] if expected_seconds is None else [expected_seconds])

    async def connect(self, provider, **values):
        defaults = dict(
            url=f"https://{provider}.test",
            server_user_id="1",
            token="fixture",
            sync_collection=False,
            push_collection=True,
            push_watched=True,
            push_favorites=True,
            push_ratings=True,
            push_playback=True,
        )
        conn = MediaServerConnection(user_id=self.uid, type=provider, name=provider, **(defaults | values))
        self.db.add(conn)
        await self.db.flush()
        # PostgreSQL now() is constant across the test's outer transaction.
        # Simulate the previous cycle predating this transaction's new watches.
        self.db.add(
            StreamBaseline(
                connection_id=conn.id,
                user_id=self.uid,
                approved=True,
                observed_at=datetime(2020, 1, 1),
                snapshot={"mappings": {IMDB: TMDB}},
            )
        )
        await self.db.commit()
        return conn

    async def pull(self, conn):
        job = SyncJob(
            user_id=self.uid,
            source=CollectionSource(conn.type),
            connection_id=conn.id,
            status=SyncStatus.pending,
            job_type="pull",
        )
        self.db.add(job)
        await self.db.commit()
        factory = async_sessionmaker(
            self.connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        with (
            patch.object(server_sync, "async_sessionmaker", return_value=factory),
            patch.object(server_sync, "pre_cache_all_collected_bg", AsyncMock()),
            patch.object(
                server_sync.settings_store, "get_effective_tmdb_key", AsyncMock(return_value="fixture")
            ),
        ):
            await getattr(server_sync, f"run_{conn.type}_sync")(self.uid, job.id, 0, 0, conn.id)
        await self.db.refresh(job)
        self.assertEqual(job.status, SyncStatus.completed)
        self.assertEqual((job.stats or {}).get("errors", 0), 0)


@unittest.skipUnless(os.getenv("TRACKING_TEST_DATABASE_URL"), "Requires disposable PostgreSQL")
class ProviderReadback(MatrixCase, unittest.IsolatedAsyncioTestCase):
    async def test_registration(self):
        from core import account_sync

        self.assertEqual(
            set(account_sync.SERVER_RUNNERS),
            {"jellyfin", "emby", "plex", "stremio", "nuvio", "arvio", "steam"},
        )
        self.assertEqual(set(account_sync.CLOUD_RUNNERS), {"trakt", "simkl", "mdblist"})

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app.include_router(webhooks.router, prefix="/webhooks")
        self.remote = Remotes()
        self.enterContext(patch.object(arvio, "refresh_session", AsyncMock(return_value=arvio.ArvioSession("fixture", "fixture", 3600))))
        self.enterContext(patch("core.tmdb.find_by_external_id", AsyncMock(return_value={"movie_results": [{"id": TMDB}]})))
        client = httpx.AsyncClient
        transport = httpx.MockTransport(self.remote.request)
        self.enterContext(patch.object(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw)))
        self.enterContext(patch.object(nuvio, "_rpc", self.remote.rpc))
        self.enterContext(
            patch.object(
                nuvio,
                "refresh_session",
                AsyncMock(return_value=nuvio.NuvioSession("fixture", "fixture", 3600)),
            )
        )
        self.enterContext(patch.object(favorite_sync, "_likes", self.remote.likes))
        self.enterContext(
            patch("core.trakt_auth.ensure_valid_trakt_token_for_user", AsyncMock(return_value="fixture"))
        )
        self.enterContext(
            patch("core.trakt_auth.ensure_valid_trakt_token", AsyncMock(return_value="fixture"))
        )
        factory = async_sessionmaker(
            self.connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        self.enterContext(patch("db.AsyncSessionLocal", factory))
        self.addCleanup(self.assertEqual, self.remote.unexpected, [])

    async def clouds(self):
        for provider in ("trakt", "mdblist", "simkl"):
            self.db.add(CloudBaseline(user_id=self.uid, provider=provider, approved=True))
            setattr(self.settings, provider + "_push_watched", True)
            setattr(self.settings, provider + "_push_ratings", True)
            if provider != "mdblist":
                setattr(self.settings, provider + "_client_id", "fixture")
                setattr(self.settings, provider + "_access_token", "fixture")
        self.settings.mdblist_api_key = "fixture"
        self.settings.bingebase_webhook_url = "https://bingebase.test/webhook"
        self.settings.bingebase_push_watched = True
        await self.db.commit()

    async def check_playback(self, seconds, watches=0):
        scope = dict(user_id=self.uid, media_id=self.movie.id)
        positions = await self.db.scalars(select(PlaybackProgress.progress_seconds).filter_by(**scope))
        self.assertEqual(positions.all(), [] if seconds is None else [seconds])
        await self.check_continue_watching(seconds)
        events = (await self.db.execute(select(WatchEvent.id, WatchEvent.watched_at, WatchEvent.provisional,
            WatchEvent.completed).filter_by(**scope))).all()
        self.assertEqual([event.completed for event in events], [True] * watches)
        if watches:
            return events[0]

    def seed_resume(self):
        self.remote.plex["viewOffset"] = 300000
        self.remote.jellyfin["UserData"]["PlaybackPositionTicks"] = 3000000000
        self.remote.items[IMDB] = {
            "_id": IMDB, "type": "movie", "name": self.movie.title, "_mtime": "2025-01-02T03:04:05Z",
            "state": {"timeOffset": 300000, "duration": 1200000, "lastWatched": 1735787045000},
        }
        self.remote.nuvio["watch_progress"] = [dict(content_id=IMDB, content_type="movie",
            title=self.movie.title, position=300000, duration=1200000, progress_key=IMDB,
            last_watched=1735787045000, updated_at="2025-01-02T03:04:05Z")]

    async def check_pull_toggle(self, provider):
        source = await self.connect(provider, sync_playback=False, sync_watched=True)
        self.seed_resume()
        await self.pull(source)
        await self.check_playback(None)
        source.sync_playback = True
        if provider == "stremio":
            self.remote.items[IMDB]["_mtime"] = "2027-01-03T03:04:05Z"
            self.remote.items[IMDB]["state"]["lastWatched"] = 1798945445000
        await self.db.commit()
        await self.pull(source)
        await self.check_playback(300)

    async def test_plex_pull_toggle(self):
        await self.check_pull_toggle("plex")

    async def test_jellyfin_pull_toggle(self):
        await self.check_pull_toggle("jellyfin")

    async def test_arvio_pull_toggle(self):
        await self.check_pull_toggle("arvio")

    async def test_nuvio_pull_toggle(self):
        await self.check_pull_toggle("nuvio")

    async def test_stremio_pull_toggle(self):
        await self.check_pull_toggle("stremio")

    async def webhook(self, conn, event, seconds=0, **extra):
        response = await self.client.post(f"/webhooks/jellyfin/{conn.id}", params={"api_key": self.owner.api_key},
            json=dict(NotificationType=event, ItemType="Movie", ItemId="41", Provider_tmdb=str(TMDB),
                Name=self.movie.title, RunTimeTicks=12000000000, PlaybackPositionTicks=seconds * 10000000, **extra))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    async def test_jellyfin_disabled_progress_and_partial_stop(self):
        conn = await self.connect("jellyfin", sync_playback=False, sync_watched=True)
        self.db.add(PlaybackProgress(
            user_id=self.uid, media_id=self.movie.id, progress_percent=0.15,
            progress_seconds=180,
        ))
        await self.db.commit()
        await self.webhook(conn, "PlaybackProgress", 300)
        await self.check_playback(180)
        await self.webhook(conn, "PlaybackStop", 300)
        await self.check_playback(180)
        await self.webhook(conn, "PlaybackStop", PlayedToCompletion=True)
        await self.check_playback(None, 1)

    async def test_mixed_playback_toggles_and_completion_across_simultaneous_providers(self):
        source = await self.connect("stremio", sync_playback=True)
        enabled_peer = await self.connect("plex", push_playback=True, push_watched=True)
        disabled_peer = await self.connect("jellyfin", push_playback=False, push_watched=False)
        await self.map_files(source, enabled_peer, disabled_peer)
        self.remote.items[IMDB] = {
            "_id": IMDB, "type": "movie", "name": self.movie.title,
            "_mtime": "2025-01-02T03:04:05Z",
            "state": {"timeOffset": 300000, "duration": 1200000, "lastWatched": 1735787045000},
        }
        await self.pull(source)
        await self.check_playback(300)

        record = {
            "content_id": IMDB, "content_type": "movie", "position": 301000,
            "duration": 1200000, "modified_at": "2025-01-03T03:04:05Z",
        }
        self.db.add(TrackedEntry(user_id=self.uid, media_id=self.movie.id, status="watching"))
        await self.db.commit()
        # Exercise the provider delivery boundary with the mixed destination
        # settings. The disabled destination must remain untouched.
        await stream_actions.queue_progress_update(self.db, source, self.movie, record)
        actions = await self.db.scalars(select(StreamAction).filter_by(
            user_id=self.uid, media_id=self.movie.id, action="upsert", state="pending",
        ))
        queued_connections = {action.connection_id for action in actions}
        self.assertIn(enabled_peer.id, queued_connections)
        self.assertNotIn(disabled_peer.id, queued_connections)
        await stream_actions.dispatch_stream_actions(self.db, self.uid)
        self.assertEqual(self.remote.plex.get("viewOffset"), 301000)
        self.assertEqual(self.remote.jellyfin["UserData"].get("PlaybackPositionTicks", 0), 0)

        self.db.add(WatchEvent(
            user_id=self.uid, media_id=self.movie.id, completed=True,
            watched_at=datetime(2025, 1, 2, 3, 5),
        ))
        await self.db.execute(
            delete(PlaybackProgress).where(
                PlaybackProgress.user_id == self.uid, PlaybackProgress.media_id == self.movie.id,
            )
        )
        await self.db.commit()
        await watch_delivery.push_watch_state(
            self.db, self.uid, [self.movie.id], watched=True, exclude_connection_id=source.id,
        )
        self.assertEqual(self.remote.plex["viewCount"], 1)
        self.assertFalse(self.remote.jellyfin["UserData"]["Played"])
        self.assertEqual(await self.db.scalar(select(PlaybackProgress).filter_by(
            user_id=self.uid, media_id=self.movie.id,
        )), None)

        self.remote.items[IMDB]["state"].update(timesWatched=1, timeOffset=300000)
        self.remote.items[IMDB]["_mtime"] = "2025-01-03T03:04:05Z"
        await self.pull(source)
        await self.check_playback(None, 1)

    async def overlap_connections(self):
        direct = await self.connect("jellyfin")
        await self.map_files(direct)
        # An independently connected pull-only profile must receive no writes.
        empty = await self.connect("nuvio", server_user_id="1", push_collection=False,
                                   push_watched=False, push_playback=False, push_favorites=False)
        backed = await self.connect("nuvio", server_user_id="2")
        await self.pull(empty)
        self.seed_resume()
        profile = self.remote.nuvio_profiles[2]
        profile["watch_progress"] = self.remote.nuvio.pop("watch_progress")
        self.remote.jellyfin["UserData"]["PlaybackPositionTicks"] = 0
        return direct, backed, empty, profile

    async def check_empty_profile(self, empty):
        await self.pull(empty)
        self.assertNotIn(1, self.remote.profile_writes)
        self.assertFalse(any(self.remote.nuvio.values()))
        await self.check_playback(None, 1)

    async def test_nuvio_jellyfin_backed_overlap_with_direct_jellyfin_and_profile_isolation(self):
        direct, backed, empty, profile = await self.overlap_connections()
        stale = profile["watch_progress"]
        data = self.remote.jellyfin["UserData"]
        data.update(PlaybackPositionTicks=3000000000)
        await self.pull(direct)
        await self.check_playback(300)
        data.update(Played=True, PlayCount=1, PlaybackPositionTicks=0, LastPlayedDate="2025-01-02T03:20:00Z")
        await self.pull(direct)
        event = await self.check_playback(None, 1)
        profile.update(watch_progress=stale, watched_items=[])
        before = list(self.remote.playback_writes)
        await self.pull(backed)
        self.assertEqual(await self.check_playback(None, 1), event)
        self.assertEqual(self.remote.playback_writes, before)
        await self.check_empty_profile(empty)

    async def test_nuvio_completion_propagates_once_to_direct_jellyfin(self):
        direct, backed, empty, profile = await self.overlap_connections()
        self.db.add(TrackedEntry(user_id=self.uid, media_id=self.movie.id, status="watching",
                                 status_changed_at=datetime(2020, 1, 1)))
        await self.db.commit()
        await self.pull(backed)
        await self.check_playback(300)
        data = self.remote.jellyfin["UserData"]
        self.assertEqual(data["PlaybackPositionTicks"], 3000000000)
        await self.pull(direct)
        await self.check_playback(300)
        profile.update(watch_progress=[], watched_items=[dict(
            content_id=IMDB, content_type="movie", title=self.movie.title, watched_at=1735788000000)])
        await self.pull(backed)
        self.assertTrue(data["Played"])
        self.assertEqual(self.remote.playback_writes, [
            ("jellyfin", "/UserItems/41/UserData"), ("jellyfin", "/Users/1/PlayedItems/41")])
        event = await self.check_playback(None, 1)
        before = list(self.remote.playback_writes)
        await self.pull(direct)
        await self.pull(backed)
        self.assertEqual(await self.check_playback(None, 1), event)
        self.assertEqual(self.remote.playback_writes, before)
        await self.check_empty_profile(empty)

    async def test_jellyfin_webhook_then_scheduled_pull(self):
        conn = await self.connect("jellyfin")
        data = self.remote.jellyfin["UserData"]
        data["PlaybackPositionTicks"] = 3000000000
        await self.webhook(conn, "PlaybackProgress", 300)
        await self.check_playback(300)
        await self.pull(conn)
        await self.check_playback(300)
        with patch.object(webhooks.scrobble_delivery, "forward", AsyncMock()) as forward:
            await self.webhook(conn, "PlaybackStop", 1080)
            forward.assert_awaited_once()
            self.assertEqual(forward.await_args.args[2:], ("stop", 0.9))
        event = await self.check_playback(None, 1)
        self.assertTrue(event.provisional)
        authoritative = event.watched_at
        data.update(Played=True, PlayCount=1, LastPlayedDate=authoritative.isoformat()+"Z")
        for _ in range(2):
            await self.pull(conn)
            confirmed = await self.check_playback(None, 1)
            self.assertEqual((confirmed.id, confirmed.provisional), (event.id, False))
        self.assertEqual(self.remote.playback_writes, [])

    async def map_files(self, *connections):
        collection = Collection(user_id=self.uid, media_id=self.movie.id)
        self.db.add(collection)
        await self.db.flush()
        for conn in connections:
            self.db.add(CollectionFile(collection_id=collection.id, connection_id=conn.id,
                source=CollectionSource(conn.type), source_id="41" if conn.type=="jellyfin" else "31"))
        await self.db.commit()

    async def test_jellyfin_push_echo_and_unwatch(self):
        conn = await self.connect("jellyfin")
        peer = await self.connect("plex")
        await self.map_files(conn, peer)
        self.db.add(WatchEvent(user_id=self.uid, media_id=self.movie.id, completed=True, watched_at=datetime(2025,1,1)))
        await self.db.commit()
        with patch.object(webhooks.scrobble_delivery, "forward", AsyncMock()) as forward:
            await watch_delivery.push_watch_state(self.db, self.uid, [self.movie.id], watched=True, exclude_connection_id=peer.id)
            self.assertTrue(self.remote.jellyfin["UserData"]["Played"])
            await self.webhook(conn, "UserDataSaved", SaveReason="TogglePlayed", Played=True)
            await self.check_playback(None, 1)
            forward.assert_not_awaited()
        self.remote.plex["viewCount"] = 1
        self.remote.playback_writes.clear()
        await self.webhook(conn, "UserDataSaved", SaveReason="TogglePlayed", Played=False)
        await self.check_playback(None)
        self.assertEqual(self.remote.plex["viewCount"], 0)
        self.assertEqual(self.remote.playback_writes, [("plex", "/:/unscrobble")])

    async def test_stremio_library_and_resume_pull(self):
        source = await self.connect("stremio", sync_collection=True)
        self.remote.items[IMDB] = {
            "_id": IMDB,
            "type": "movie",
            "name": self.movie.title,
            "state": {"timeOffset": 300000, "duration": 1200000, "lastWatched": 1735787045000},
        }
        await self.check_stream_pull(source)

    async def test_nuvio_library_and_resume_pull(self):
        source = await self.connect("nuvio", sync_collection=True)
        item = {"content_id": IMDB, "content_type": "movie", "title": self.movie.title}
        self.remote.nuvio["library"] = [item]
        self.remote.nuvio["watch_progress"] = [
            dict(item, position=300000, duration=1200000, progress_key=IMDB, last_watched=1735787045000)
        ]
        await self.check_stream_pull(source)

    async def check_stream_pull(self, source):
        with patch(
            "core.tmdb.find_by_external_id", AsyncMock(return_value={"movie_results": [{"id": TMDB}]})
        ):
            await self.pull(source)
        state = await streaming_library.library_state(self.db, self.uid, self.movie.id)
        self.assertTrue(state["in_library"], state)
        values = {"user_id": self.uid, "media_id": self.movie.id}
        self.assertEqual(
            await self.db.scalar(select(PlaybackProgress.progress_seconds).filter_by(**values)), 300
        )
        self.assertIsNone(await self.db.scalar(select(WatchEvent).filter_by(**values, completed=True)))
        await self.check_continue_watching(300)
        self.viewer = self.friend
        await self.check_continue_watching(None)

    async def test_pull_trakt(self):
        from core import trakt_sync

        await self.check_tracker_pull("trakt", trakt_sync)

    async def test_pull_simkl(self):
        from core import simkl_sync

        await self.check_tracker_pull("simkl", simkl_sync)

    async def test_pull_mdblist(self):
        from core import mdblist_sync

        await self.check_tracker_pull("mdblist", mdblist_sync)

    async def check_tracker_pull(self, source, module):
        await self.clouds()
        self.settings.simkl_sync_lists = False
        self.settings.mdblist_sync_watchlist = False
        history = "watched" if source == "mdblist" else "history"
        self.remote.cloud[source, history][TMDB] = {"watched_at": "2025-01-02T03:04:05Z"}
        self.remote.cloud[source, "ratings"][TMDB] = {"rating": 7}
        factory = async_sessionmaker(
            self.connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        for cycle in range(2):
            job = SyncJob(
                user_id=self.uid, source=CollectionSource(source), status=SyncStatus.pending, job_type="pull"
            )
            self.db.add(job)
            await self.db.commit()
            with patch.object(module, "async_sessionmaker", return_value=factory):
                await getattr(module, f"run_{source}_sync")(self.uid, job.id)
            await self.db.refresh(job)
            self.assertEqual(job.status, SyncStatus.completed)
            self.assertEqual(job.stats.get("errors", 0), 0)
            events = await self.db.scalars(
                select(WatchEvent.watched_at).filter_by(
                    user_id=self.uid, media_id=self.movie.id, completed=True
                )
            )
            self.assertEqual(events.all(), [datetime(2025, 1, 2, 3, 4, 5)])
            self.assertEqual(
                await self.db.scalar(
                    select(Rating.rating).filter_by(user_id=self.uid, media_id=self.movie.id)
                ),
                7,
            )
            self.assertFalse(any(provider == source for provider, _, _ in self.remote.writes))
            for peer in {"trakt", "simkl", "mdblist"} - {source}:
                self.assertEqual(self.remote.cloud[peer, "ratings"][TMDB]["rating"], 7)
            if cycle == 0:
                first_writes = list(self.remote.writes)
            else:
                self.assertEqual(self.remote.writes, first_writes)

    async def test_cloud_collection_add_remove_preserves_other_titles(self):
        from core import outbound_sync

        await self.clouds()
        self.settings.trakt_push_collection = self.settings.mdblist_push_collection = True
        for provider in ("trakt", "mdblist"):
            self.remote.cloud[provider, "collection"][42] = {}
        self.db.add(Collection(user_id=self.uid, media_id=self.movie.id))
        await self.db.commit()
        for add in (True, False):
            ids = {self.movie.id}
            await outbound_sync.fan_out_changes(
                self.db,
                self.uid,
                None,
                set(),
                {},
                self.settings,
                new_collected_ids=ids if add else set(),
                removed_collected_ids=set() if add else ids,
                require_success=True,
            )
            expected = {42, TMDB} if add else {42}
            rows = (await trakt.get_collection("fixture", "fixture"))["movies"]
            self.assertEqual({row["movie"]["ids"]["tmdb"] for row in rows}, expected)
            self.assertEqual(set(self.remote.cloud["mdblist", "collection"]), expected)

    async def test_server_change_reaches_all_peers_once_without_source_echo(self):
        await self.clouds()
        self.assertTrue(await trakt.validate_token("fixture", "fixture"))
        self.assertTrue(await simkl.validate_token("fixture", "fixture"))
        self.assertTrue(await mdblist.validate_api_key("fixture"))
        self.assertEqual((await stremio.validate_auth_key("fixture"))["_id"], "fixture")
        source = await self.connect("jellyfin")
        target = await self.connect("plex")
        self.assertTrue(await plex.validate_connection(target.url, target.token))
        await self.connect("stremio")
        await self.connect("nuvio")
        movie = self.movie.id
        watched = datetime(2026, 1, 1, 12)
        self.db.add(WatchEvent(user_id=self.uid, media_id=movie, completed=True, watched_at=watched))
        self.db.add(Rating(user_id=self.uid, media_id=movie, rating=8.0))
        collection = Collection(user_id=self.uid, media_id=movie)
        self.db.add(collection)
        await self.db.flush()
        for conn in (target, source):
            self.db.add(
                CollectionFile(
                    collection_id=collection.id,
                    connection_id=conn.id,
                    source=CollectionSource(conn.type),
                    source_id="31",
                )
            )
        await self.db.commit()
        # The input is an approved server delta. AnyList owns all routing and conversion.
        with patch("core.outbound_sync.record_plex_pending_push", AsyncMock()):
            await propagate_media_server_pull(
                self.db, conn=source, watched_ids={movie}, ratings={(movie, None): 8.0}
            )
        plex_item = await plex.get_item(target.url, target.token, "31")
        self.assertEqual((plex_item["viewCount"], plex_item["userRating"]), (1, 8))
        (st_item,) = await stremio.datastore_get("fixture", ids=[IMDB])
        self.assertEqual(st_item["state"]["timesWatched"], 1)
        async with httpx.AsyncClient() as client:
            history = await nuvio._pull_watched_items(client, "https://nuvio.test", "fixture", 1)
        self.assertEqual([row["content_id"] for row in history], [IMDB])
        self.assertEqual(self.remote.writes.count(("bingebase", "playback.stop", TMDB)), 1)
        for provider, history, scores in (
            (
                "trakt",
                await trakt.get_history_movies("fixture", "fixture"),
                await trakt.get_ratings("fixture", "fixture"),
            ),
            (
                "simkl",
                (await simkl.get_all_items("fixture", "fixture"))["movies"],
                await simkl.get_ratings("fixture", "fixture"),
            ),
            (
                "mdblist",
                (await mdblist.get_watched("fixture"))["movies"],
                await mdblist.get_ratings("fixture"),
            ),
        ):
            with self.subTest(provider=provider):
                self.assertEqual([row["movie"]["ids"]["tmdb"] for row in history], [TMDB])
                self.assertEqual(
                    [
                        (row["movie"]["ids"]["tmdb"], row.get("rating", row.get("user_rating")))
                        for row in scores["movies"]
                    ],
                    [(TMDB, 8)],
                )
        self.assertEqual(len(self.remote.writes), 7)
        self.assertEqual(
            (
                await self.db.scalars(
                    select(WatchEvent.watched_at).filter_by(media_id=movie, user_id=self.uid)
                )
            ).all(),
            [watched],
        )
        self.assertEqual(
            await self.db.scalar(select(Rating.rating).filter_by(media_id=movie, user_id=self.uid)), 8
        )

    async def test_cloud_source_exclusion_and_disabled_destination(self):
        await self.clouds()
        self.settings.mdblist_push_watched = False
        self.db.add(
            WatchEvent(
                user_id=self.uid, media_id=self.movie.id, completed=True, watched_at=datetime(2026, 1, 1)
            )
        )
        await self.db.commit()
        for complete in (False, True):
            await propagate_cloud_pull(
                self.db,
                user_id=self.uid,
                provider="trakt",
                watched_ids={self.movie.id},
                ratings={},
                complete=complete,
            )
            expected = [("simkl", "/sync/history", TMDB), ("bingebase", "playback.stop", TMDB)]
            self.assertCountEqual(self.remote.writes, expected if complete else [])
        self.assertEqual((await mdblist.get_watched("fixture"))["movies"], [])
        self.assertEqual(await trakt.get_history_movies("fixture", "fixture"), [])

    async def test_library_add_remove_preserves_unrelated_titles_and_favorites(self):
        await self.clouds()
        self.settings.trakt_push_favorites = True
        await self.connect("stremio")
        await self.connect("nuvio")
        self.remote.items["tt99"] = {"_id": "tt99", "type": "movie", "name": "Other"}
        self.remote.nuvio["library"] = [{"content_id": "tt99", "content_type": "movie", "title": "Other"}]
        for desired in (True, False):
            await favorite_sync.set_local(self.db, self.uid, self.movie.id, desired)
            await favorite_sync.local_edit(self.db, self.uid, self.movie.id, desired)
            await self.db.commit()
            await favorite_sync.dispatch(self.db, self.uid)
            await streaming_library.set_library_intent(self.db, self.uid, self.movie.id, desired)
            await streaming_library.dispatch_library_deliveries(self.db, self.uid, self.movie.id)
            state = await streaming_library.library_state(self.db, self.uid, self.movie.id)
            self.assertFalse(state["pending"], state)
            self.assertEqual(state["in_library"], desired)
            self.assertEqual([r["in_library"] for r in state["connections"]], [desired, desired])
            expected = {"tt99", IMDB} if desired else {"tt99"}
            rows = await stremio.datastore_get("fixture", all_items=True)
            self.assertEqual({r["_id"] for r in rows if not r.get("removed") and not r.get("temp")}, expected)
            async with httpx.AsyncClient() as client:
                library = await nuvio._pull_library(client, "https://nuvio.test", "fixture", 1)
                favorites = await trakt._get_all_pages(client, "/sync/favorites", {})
            self.assertEqual({r["content_id"] for r in library}, expected)
            self.assertEqual([r["movie"]["ids"]["tmdb"] for r in favorites], [TMDB] if desired else [])
            self.assertEqual(favorite_sync._likes("GET", "fixture", IMDB, "movie") == "loved", desired)
            self.assertEqual(bool(await self.db.get(MediaFavorite, (self.uid, self.movie.id))), desired)

    async def test_arvio_pull_resume_then_push_to_plex_stremio_and_nuvio(self):
        source = await self.connect("arvio", push_watched=False, push_collection=False)
        with patch.object(
            arvio, "refresh_session", AsyncMock(return_value=arvio.ArvioSession("fixture", "fixture", 3600))
        ):
            await self.pull(source)
        progress = await self.db.scalar(
            select(PlaybackProgress).filter_by(user_id=self.uid, media_id=self.movie.id)
        )
        self.assertEqual(progress.progress_seconds, 300)
        await self.check_continue_watching(300)
        record = {
            "content_id": IMDB,
            "content_type": "movie",
            "position": progress.progress_seconds * 1000,
            "duration": 1200000,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        target = await self.connect("plex")
        await server_personal.push_progress(target, self.movie, record)
        item = await plex.get_item(target.url, target.token, "31")
        self.assertEqual((item["viewOffset"], item["viewCount"]), (300000, 0))
        await stream_actions.push_stremio_progress("fixture", record)
        for restore, offset in ((None, 300000), (False, 0), (True, 300000)):
            if restore is not None:
                await stream_actions.dismiss_stremio("fixture", record, restore=restore)
            (row,) = await stremio.datastore_get("fixture", ids=[IMDB])
            self.assertFalse(row["removed"])
            self.assertTrue(row["temp"])
            self.assertEqual(row["state"]["timeOffset"], offset)
            library, watched, resume, _ = await server_sync._stremio_records([row])
            self.assertEqual((library, watched), ([], []))
            self.assertEqual([r["position"] for r in resume if r["position"]], [offset] if offset else [])
        conn = await self.connect("nuvio")
        await stream_actions.push_nuvio_progress(self.db, conn, record)
        async with httpx.AsyncClient() as client:
            args = (client, conn.url, "fixture", 1)
            for hidden in (True, False):
                await nuvio.update_next_up_dismissals(
                    *args,
                    hide=[IMDB] if hidden else [],
                    show=[] if hidden else [IMDB],
                    seeds={IMDB: [(1, 2)]},
                )
                for adapter in nuvio.SETTINGS_ADAPTERS:
                    blob = await nuvio._pull_profile_settings(*args, adapter)
                    self.assertEqual(
                        {k.split("|")[0] for k in adapter.dismissals(blob)}, {IMDB} if hidden else set()
                    )
                rows = await nuvio._pull_watch_progress(*args)
                self.assertEqual([(r["content_id"], r["position"]) for r in rows], [(IMDB, 300000)])

    async def test_success_response_without_persisted_resume_fails_verification(self):
        self.remote.items[IMDB] = {"_id": IMDB, "type": "movie", "state": {"timeOffset": 0}}
        self.remote.ignore_put = True
        record = {
            "content_id": IMDB,
            "content_type": "movie",
            "position": 300000,
            "duration": 1200000,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        with self.assertRaises(stremio.StremioAPIError):
            await stream_actions.push_stremio_progress("fixture", record)

    async def test_watchlist_routes_persist_and_remove_on_the_correct_accounts(self):
        from models.lists import List, ListItem
        from routers import lists

        await self.clouds()
        self.settings.mdblist_push_watchlist = True
        self.settings.trakt_push_lists = True
        await self.connect("plex", plex_push_watchlist=True)
        shared = List(
            user_id=self.uid, name="Watchlist", trakt_slug="__watchlist__", mdblist_slug="__watchlist__"
        )
        discover = List(user_id=self.uid, name="Plex", trakt_slug="__plex_watchlist__")
        self.db.add_all([shared, discover])
        await self.db.commit()
        self.enterContext(patch.object(plex, "resolve_tmdb_ratingkey", AsyncMock(return_value="31")))
        self.enterContext(patch("core.tmdb.get_movie", AsyncMock(return_value={"adult": False})))
        for listing in (shared, discover):
            self.settings.trakt_push_lists = listing is shared
            await self.db.commit()
            body = lists.ListItemAdd(media_id=self.movie.id, media_type="movie")
            await lists.add_list_item(listing.id, body, self.db, self.owner)
            query = select(ListItem.id).filter_by(list_id=listing.id, media_id=self.movie.id)
            item_id = (await self.db.scalars(query)).one()
            for present in (True, False):
                if not present:
                    await lists.remove_list_item(listing.id, item_id, self.db, self.owner)
                self.assertEqual(await self.db.scalar(query) is not None, present)
                expected = [TMDB] if present and listing is shared else []
                for rows in (
                    await trakt.get_watchlist("fixture", "fixture"),
                    (await mdblist.get_watchlist("fixture"))["movies"],
                ):
                    self.assertEqual([r["movie"]["ids"]["tmdb"] for r in rows], expected)
                self.assertEqual(
                    [r["ratingKey"] for r in await plex.get_watchlist("fixture")],
                    ["31"] if present and listing is discover else [],
                )

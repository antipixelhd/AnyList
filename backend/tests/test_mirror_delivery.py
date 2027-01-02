"""Only synthetic provider facts, isolated databases and disposable schemas."""
import hashlib
import json
import sqlite3
import os
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch, AsyncMock

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.mirror.contracts import decode
from core.mirror.consumer import batch, project
from core.mirror.feed import artifact, manifest, publish, snapshot
from migrations.versions import mt172_mirror_delivery
from models.catalogue import CatalogueEntity as E, CatalogueIdentity as I, CatalogueRelationship as R, MetadataSnapshot as S, CatalogueCredit, ScreenCharacter, BookEdition

URL = os.getenv("STATISTICS_TEST_DATABASE_URL") or os.getenv("TRACKING_TEST_DATABASE_URL")
SCOPE = "igdb.media"


def fact(image="a", steam="101"):
    return {"op": "project", "steam": steam, "fields": {"artwork": [image],
            "scene_artwork": [], "igdb_artwork_state": "available", "artwork_policy_version": 7}}


class Feed:
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def send(self, records, owner=1):
        def generate(db, emit):
            for native, body in records.items():
                emit(f"igdb.game:{native}", body)
        publish(self.root, SCOPE, owner, "test", generate, force=True)


class ContractTests(Feed, unittest.TestCase):
    def test_reconciliation_worker_imports_before_annotations_are_deferred(self):
        from core import game_imdb_local_mirror as worker
        self.assertTrue(callable(worker.LocalIGDBMirror))
        self.assertTrue(callable(worker.LocalReferenceIndex))
        self.assertTrue(callable(worker._evaluate_game))

    def test_store_evidence_matches_exact_product_and_provider(self):
        from core.mirror.store_platforms import platforms, address
        ref = dict(source="steam", uid="100", name="Original")
        data = dict(type="game", steam_appid=100, name="Original", platforms=dict(windows=True))
        for change, expected in (({}, [6]), ({"type": "dlc"}, []), ({"steam_appid": 101}, []),
                                 ({"name": "Original Director's Cut"}, [])):
            page = json.dumps({"100": dict(success=True, data=data | change)})
            self.assertEqual(platforms(ref, page), expected)
        ms = dict(source="microsoft", uid="123456789ABC", name="Original")
        page = "<title>Original - Download and play on Windows | Microsoft Store</title>/detail/123456789abc"
        self.assertEqual(platforms(ms, page), [6])
        self.assertFalse(platforms(ms, page.replace("Original", "Remake")))
        itch = dict(source="itch", uid="100", name="Original", url="https://studio.itch.io/game")
        self.assertEqual(address(itch), itch["url"])
        with self.assertRaises(ValueError):
            address(dict(itch, url="https://studio.itch.io.evil.example/game"))
        page = ('<title>Original by studio</title><div data-game_id="100"></div>'
                '<td>Platforms</td><td><a href="https://itch.io/games/platform-linux">Linux</a></td>')
        self.assertEqual(platforms(itch, page), [3])
        self.assertFalse(platforms(itch, page.replace("100", "300")))

    def test_store_proof_fails_closed_on_missing_review_or_new_evidence(self):
        from core.mirror.admissions import store_candidate
        from core.mirror.store_platforms import reference
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE games(id,facts);
            CREATE TABLE observation(endpoint,native);
            CREATE TABLE unresolved(endpoint,native);
            CREATE TABLE work(endpoint,native);
            CREATE TABLE source_change(endpoint,native);
        """)
        raw = dict(name="Original", slug="original", id=7, game_type=0, updated_at=9, checksum="x",
                   cover=dict(id=4, image_id="img"), external_games=[
                       dict(id=19, uid="123", external_game_source=dict(id=1))])
        db.execute("INSERT INTO games VALUES(7,?)", (json.dumps(raw),))
        proof = dict(ref=reference(raw), checked=int(time.time()), platforms=[6])
        review = dict(clear=True, capture="x", cover="img", slug="original", updated=9, checked=10, ref=19)
        self.assertIsNone(store_candidate(db, db, 7, proof, {}))
        self.assertIsNone(store_candidate(db, db, 7, dict(proof, checked=1), review))
        body = store_candidate(db, db, 7, proof, review)
        self.assertEqual(body["basis"], "steam")
        self.assertNotIn("themes", body["fields"])
        db.execute("INSERT INTO work VALUES('external_games',19)")
        self.assertIsNone(store_candidate(db, db, 7, proof, review))

    def test_announcements_need_current_developer_and_no_mobile_or_conflict(self):
        from core.mirror.admissions import announcement
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE observation(endpoint,native,blocked,checksum,data);
            CREATE TABLE field_time(endpoint,native,field,stamp);
            CREATE TABLE unresolved(endpoint,native);
            CREATE TABLE work(endpoint,native);
            CREATE TABLE source_change(endpoint,native);
            INSERT INTO observation VALUES('involved_companies',2,0,'a','{"game":1,"company":9,"developer":true}');
            INSERT INTO observation VALUES('external_games',3,0,'b','{"game":1,"external_game_source":13}');
        """)
        data = dict(game_type=0, name="New", slug="new", cover=7, themes=[], summary="Hello",
                    involved_companies=[2], websites=[4])
        db.executemany("INSERT INTO field_time VALUES('games',1,?,100)", [(k,) for k in data])
        reasons = {"new_game_hold", "unknown_eligibility"}
        self.assertTrue(announcement(db, 1, data, 100, reasons))
        self.assertTrue(announcement(db, 1, dict(data, first_release_date=1861833600), 100, reasons))
        for change in ({"external_games": [3]}, {"game_status": 6}, {"ports": [8]}, {"first_release_date": 50}):
            self.assertFalse(announcement(db, 1, data | change, 100, reasons))
        self.assertFalse(announcement(db, 1, data, 100, reasons | {"verify_membership"}))
        self.assertFalse(announcement(db, 1, data, 101, reasons))
        db.execute("UPDATE observation SET blocked=1")
        self.assertFalse(announcement(db, 1, data, 100, reasons))

    def test_platformless_capture_needs_complete_newer_evidence(self):
        from core.mirror.admissions import newly_platformed
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE games(id,facts); CREATE TABLE field_time(endpoint,native,field,stamp);")
        old = dict(id=19, name="Game", slug="game", game_type=0, updated_at=9)
        data = dict(old, platforms=[6], themes=[], cover=4)
        db.executemany("INSERT INTO field_time VALUES('games',19,?,10)", [(k,) for k in data])
        for change, expected in (({}, True), ({"slug": "other"}, False), ({"platforms": [6]}, False),
                                ({"themes": [42]}, False), ({"updated_at": 10}, False),
                                ({"ports": [1]}, False), ({"version_parent": 1}, False)):
            db.execute("DELETE FROM games")
            db.execute("INSERT INTO games VALUES(19,?)", (json.dumps({**old, **change}),))
            self.assertEqual(newly_platformed(db, db, 19, data, 10, {"verify_cover"}), expected)
        db.execute("UPDATE games SET facts=?", (json.dumps(old),))
        self.assertFalse(newly_platformed(db, db, 19, data, 10, {"verify_membership"}))
        db.execute("UPDATE field_time SET stamp=9 WHERE field='themes'")
        self.assertFalse(newly_platformed(db, db, 19, data, 10, set()))

    def test_historical_cover_requires_exact_current_evidence(self):
        from core.mirror.admissions import admission_cover
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE observation(endpoint,native,revision,checksum,blocked,data);
            CREATE TABLE unresolved(endpoint,native,revision,reason,evidence);
            CREATE TABLE work(endpoint,native);
            CREATE TABLE source_change(endpoint,native);
            INSERT INTO observation VALUES('covers',4,7,'old',0,'{"game":19,"image_id":"abc"}');
        """)
        update = dict(game=19, image_id="abc", checksum="new")
        for rev, events, expected in ((7, [[2, update]], "abc"), (6, [[2, update]], None),
                                      (7, [[2, dict(update, game=20)]], None),
                                      (7, [[2, dict(update, image_id="def")]], None),
                                      (7, [[4, update]], None), (7, [[2, update]] * 2, None)):
            db.execute("DELETE FROM unresolved")
            db.execute("INSERT INTO unresolved VALUES('covers',4,?,'ambiguous_order',?)", (rev, json.dumps(events)))
            self.assertEqual(admission_cover(db, 19, 4), expected)
        self.assertEqual(db.execute("SELECT count(*) FROM unresolved").fetchone(), (1,))

    def test_strict_scope_and_expiry(self):
        for key, body in [("igdb.game:0", fact()), ("igdb.game:1", dict(fact(), entity_id=8)),
                          ("igdb.game:2", fact("https://bad")), ("tmdb.movie:2", fact())]:
            with self.assertRaises(ValueError):
                decode(SCOPE, key, json.dumps(body))
        with self.assertRaises(ValueError):
            decode("tmdb.titles", "tmdb.movie:2", json.dumps(dict(
                op="project", fields={"name": "Name"}, observed=1, expires=int(time.time()) - 1)))

    def test_corruption_stale_publisher_and_crash(self):
        self.send({1: fact()}, 2)
        old = manifest(self.root, SCOPE)
        with self.assertRaises(ValueError):
            self.send({2: fact()}, 1)
        with self.assertRaises(ZeroDivisionError):
            publish(self.root, SCOPE, 2, "changed", lambda *_: 1 / 0)
        self.assertEqual(manifest(self.root, SCOPE), old)
        with self.assertRaises(ValueError):
            manifest(self.root, "tvdb.titles")
        path = self.root / "current.json"
        path.write_text(json.dumps({**old, "contract": 2}))
        with self.assertRaises(ValueError):
            manifest(self.root, SCOPE)
        path.write_text(json.dumps(old))
        with artifact(self.root, old).open("r+b") as out:
            out.write(b"BAD")
        with self.assertRaises(ValueError), snapshot(self.root, SCOPE):
            self.fail()

    def test_missing_manifest_does_not_restart_sequence(self):
        self.send({1: fact()})
        (self.root / "current.json").unlink()
        with self.assertRaises(ValueError):
            self.send({1: fact("new")})

    def test_compacted_inventory_and_recovery(self):
        self.send({i: fact() for i in range(1, 11)})
        self.send({i: fact() for i in range(2, 12)})
        with snapshot(self.root, SCOPE) as (meta, db):
            self.assertEqual(meta["high"], 12)
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE seq>10").fetchone()[0], 2)
            self.assertEqual(json.loads(db.execute("SELECT body FROM records WHERE key='igdb.game:1'").fetchone()[0]),
                             {"op": "suspend"})
        with self.assertRaises(ValueError):
            self.send({1: fact()})


@unittest.skipUnless(URL, "Requires disposable PostgreSQL")
class DeliveryTests(Feed, unittest.IsolatedAsyncioTestCase):
    async def deployment(self, url, target):
        if not make_url(url).database.startswith("anylist_test"):
            raise ValueError("Refusing non-test database")
        schema = "mirror_" + uuid.uuid4().hex
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        async def cleanup():
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await engine.dispose()
        self.addAsyncCleanup(cleanup)
        def migrate(conn):
            E.__table__.create(conn)
            I.__table__.create(conn)
            R.__table__.create(conn)
            S.__table__.create(conn)
            BookEdition.__table__.create(conn)
            ScreenCharacter.__table__.create(conn)
            CatalogueCredit.__table__.create(conn)
            with Operations.context(MigrationContext.configure(conn)):
                mt172_mirror_delivery.upgrade()
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(migrate)
            await conn.execute(text("CREATE TABLE private_data(id int, note text)"))
            await conn.execute(text("INSERT INTO private_data VALUES(1,'private')"))
        session = async_sessionmaker(engine)
        async with session.begin() as db:
            db.add_all([E(id=i, kind="movie" if i == 2 else "game", name=f"Local {i}",
                          attributes={"game_class": "game", "artwork": ["curated"]},
                          protected_fields=["attributes.artwork"]) for i in (1, 2, 3, 4)])
            await db.flush()
            for native, owner in ((1, target), (2, 2), (3, 4)):
                db.add(I(entity_id=owner, namespace="igdb.game", external_id=str(native), source="igdb"))
            db.add(I(entity_id=4, namespace="steam.app", external_id="103", source="reviewed"))
        return session

    async def test_steam_only_never_publishes_art_or_overrides_an_existing_app(self):
        for bad in ("0", "4294967296", "0123", 123):
            with self.assertRaises(ValueError):
                decode(SCOPE, "igdb.game:1", json.dumps({"op": "steam_only", "steam": bad}))
        session = await self.deployment(URL, 1)
        self.send({1: {"op": "steam_only", "steam": "101"}, 3: {"op": "steam_only", "steam": "333"}})
        with snapshot(self.root, SCOPE) as (meta, feed):
            async with session.begin() as db:
                self.assertEqual((await batch(db, "gallery", meta, feed))[0], {"suspended": 2})
                self.assertEqual((await batch(db, "steam", meta, feed))[0],
                                 {"changed": 1, "conflicting_binding": 1})
                self.assertEqual((await db.get(E, 1)).attributes["artwork"], ["curated"])
                self.assertEqual(set((await db.execute(select(I.entity_id, I.external_id).where(
                    I.namespace == "steam.app"))).all()), {(1,"101"), (4,"103")})

    async def test_bundle_is_evidence_only_and_keeps_other_edition_fields(self):
        session = await self.deployment(URL, 1)
        async with session.begin() as db:
            row = await db.get(E, 1)
            row.attributes = {**row.attributes, "igdb_edition_sources": {"parent_igdb_id": "51"}}
        for app, status in (("100", "changed"), ("101", "conflicting_bundle")):
            body = dict(op="project", version=1, steam_bundle_id="600", steam_app_id=app,
                        steam_bundle_erotic=False)
            publish(self.root, "igdb.bundles", 1, app, lambda db, emit: emit("igdb.game:1", body))
            with snapshot(self.root, "igdb.bundles") as (meta, feed):
                async with session.begin() as db:
                    stats, _ = await batch(db, "bundles", meta, feed)
                    self.assertEqual(stats, {status: 1})
                    sources = (await db.get(E, 1)).attributes["igdb_edition_sources"]
                    self.assertEqual((sources["steam_app_id"], sources["parent_igdb_id"]), ("100", "51"))
                    self.assertIsNone(await db.scalar(select(I.id).where(I.entity_id == 1, I.namespace == "steam.app")))

    async def test_verified_movie_replay_and_cross_reference_conflict(self):
        from core.mirror.films import publish_films, read_film

        session = await self.deployment(URL, 1)
        async with session.begin() as db:
            await db.execute(text("ALTER SEQUENCE catalogue_entities_id_seq RESTART WITH 40"))
            db.add(I(entity_id=2, namespace="imdb.title", external_id="tt42", source="reviewed"))
        source = sqlite3.connect(":memory:")
        self.addCleanup(source.close)
        source.executescript("""
            CREATE TABLE detail(kind,native,observed,expires,digest,facts);
            CREATE TABLE verified_projection(kind,native,observed,digest);
        """)
        now = int(time.time())
        for native in (81, 82, 83):
            raw = dict(id=native, title="Movie", adult=False, secret="excluded",
                       external_ids={"imdb_id": "tt42" if native == 82 else "tt11"},
                       production_companies=[{"id": 32, "name": "Studio"}],
                       credits={"cast": [{"id": 25, "name": "Actor", "credit_id": "abc",
                                          "character": "Role", "unknown": "excluded"}], "crew": []})
            facts = json.dumps(raw)
            digest = hashlib.sha256(facts.encode()).hexdigest()
            source.execute("INSERT INTO detail VALUES('movie',?,?,?,?,?)",
                           (native, now, now + 90000, digest, facts))
            if native != 83:
                source.execute("INSERT INTO verified_projection VALUES('movie',?,?,?)", (native, now, digest))
        publish(self.root, "tmdb.films", 1, "test", lambda out, emit: publish_films(source, out, emit))
        with snapshot(self.root, "tmdb.films") as (meta, feed):
            rows = feed.execute("SELECT key,seq,body FROM records ORDER BY seq").fetchall()
            self.assertEqual(len(rows), 2)
            import runpy
            audit = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                                       "ops/vps-mirrors/delivery/film_coverage.py"))
            with self.assertRaises(ValueError):
                list(audit["inventory"](iter([["tmdb.movie", "81", "movie", "0"]]), "main_keys"))
            for alias in (0, 1):
                inventory = sqlite3.connect(":memory:")
                self.addCleanup(inventory.close)
                inventory.executescript("""
                    CREATE TABLE main_keys(ns,native,kind,alias);
                    CREATE TABLE beta_keys(ns,native,kind,alias);
                    INSERT INTO main_keys VALUES('imdb.title','tt42','series',0);
                    INSERT INTO beta_keys VALUES('tmdb.movie','83','movie',0);
                    INSERT INTO beta_keys VALUES('tmdb.movie','81','movie',0);
                """)
                inventory.execute("INSERT INTO main_keys VALUES('tmdb.person','25','person',?)", (alias,))
                report = audit["coverage"](inventory, feed)
                self.assertEqual(report["occupied_imdb"], 1)
                self.assertEqual(report["occupied_imdb_series"], 1)
                self.assertEqual(report["missing_movie_no_feed_record"], 1)
                self.assertEqual(report["contributor_review"], alias)
                self.assertEqual(report["tmdb.movie"]["candidate"], 1 - alias)
            body = json.loads(rows[0][2])
            self.assertNotIn("excluded", json.dumps(read_film(feed, "81", body)))
            with self.assertRaises(ValueError):
                read_film(feed, "82", body)
            async with session.begin() as db:
                stats = await project(db, "films", rows, False, feed)
                self.assertEqual(stats, {"changed": 1, "occupied_identity": 1})
                self.assertIsNone(await db.scalar(select(CatalogueCredit.id)))
            async with session.begin() as db:
                self.assertEqual((await batch(db, "films", meta, feed))[0], {"changed": 1})
                self.assertEqual((await batch(db, "films", meta, feed))[0], {"occupied_identity": 1})
                self.assertEqual((await batch(db, "films", meta, feed))[0], {"unchanged": 1})
                self.assertEqual(await db.scalar(text("select count(*) from catalogue_credits")), 2)
                self.assertEqual(await db.scalar(text("select count(*) from catalogue_screen_characters")), 1)
                self.assertEqual(await db.scalar(text("select count(*) from mirror_holds")), 1)
                self.assertIsNone(await db.scalar(select(I.id).where(I.external_id == "82")))
                self.assertEqual((await db.get(E, 2)).name, "Local 2")

    async def test_film_retries_batch_existing_and_bound_new_graphs(self):
        session = await self.deployment(URL, 1)
        def generate(db, emit):
            for native in range(1, 68):
                emit(f"tmdb.movie:{native}", {"op": "suspend"})
        publish(self.root, "tmdb.films", 1, "test", generate)
        with snapshot(self.root, "tmdb.films") as (meta, feed):
            async with session.begin() as db:
                await db.execute(text("""INSERT INTO mirror_delivery(stream,cursor,identity_cursor)
                    VALUES ('films',67,1000)"""))
                await db.execute(text("""INSERT INTO mirror_holds(stream,key,seq,reason,evidence,retried)
                    SELECT 'films','tmdb.movie:'||i,i,'needs_refresh','{}',now()-interval '1 hour'
                    FROM generate_series(1,67) i"""))
                db.add_all([I(entity_id=2, namespace="tmdb.movie", external_id=str(i), source="tmdb")
                            for i in range(1, 66)])
                await db.flush()
                totals = []
                for _ in range(4):
                    stats, done = await batch(db, "films", meta, feed)
                    totals.append(stats["suspended"])
                    if done:
                        break
                self.assertTrue(done)
                self.assertEqual(sum(totals), 67)
                self.assertGreaterEqual(len(totals), 2)
                self.assertGreaterEqual(max(totals), 63)
                self.assertEqual(await db.scalar(text("select count(*) from mirror_holds")), 0)

    async def test_verified_alias_never_replaces_primary_gallery(self):
        session = await self.deployment(URL, 1)
        async with session.begin() as db:
            row = await db.get(E, 1)
            row.attributes = {**row.attributes, "igdb_id": "51"}
            db.add(I(entity_id=1, namespace="igdb.game", external_id="51", source="igdb"))
        for parent, status in (("52", "alias"), ("51", "verified_version_alias")):
            self.send({1: dict(fact(steam=None), version_parent=parent)})
            with snapshot(self.root, SCOPE) as (meta, feed):
                async with session.begin() as db:
                    stats, _ = await batch(db, "gallery", meta, feed)
                    self.assertEqual(stats, {status: 1})
                    self.assertNotIn("scene_artwork", (await db.get(E, 1)).attributes)
                    self.assertEqual(await db.scalar(text("select count(*) from mirror_holds")), int(parent == "52"))

    async def test_missing_parent_needs_verified_native_and_slug(self):
        session = await self.deployment(URL, 1)
        body = dict(op="admit", observed=int(time.time()), revision=7, image=None,
                    fields=dict(name="Child", slug="child", game_type=2, platforms=[6], themes=[], parent_game=1))
        async with session.begin() as db:
            await db.execute(text("ALTER SEQUENCE catalogue_entities_id_seq RESTART WITH 40"))
            row = await db.get(E, 1)
            row.attributes = {**row.attributes, "igdb_slug": "parent"}
            ident = await db.scalar(select(I).where(I.entity_id == 1))
            ident.evidence = {"cross_reference": {"namespace": "igdb.game", "external_id": "1"}}
        for slug, outcome in (("wrong", "conflicting_parent"), ("parent", "changed")):
            publish(self.root, "igdb.admissions", 1, slug,
                    lambda db, emit: emit("igdb.game:70", dict(body, parent_slug=slug)))
            with snapshot(self.root, "igdb.admissions") as (meta, feed):
                async with session.begin() as db:
                    stats, _ = await batch(db, "admissions", meta, feed)
                    self.assertEqual(stats, {outcome: 1})
                    self.assertEqual(await db.scalar(select(R.target_id)), 1 if slug == "parent" else None)

    async def test_native_admission_and_delayed_child_are_local_and_repeatable(self):
        session = await self.deployment(URL, 1)
        async with session.begin() as db:
            await db.execute(text("ALTER SEQUENCE catalogue_entities_id_seq RESTART WITH 40"))
        body = dict(op="admit", observed=int(time.time()), revision=7, image="img",
                    fields=dict(name="New", slug="new", game_type=0, platforms=[6], themes=[]))
        child = dict(body, fields=dict(body["fields"], game_type=2, parent_game=80))
        def generate(db, emit):
            emit("igdb.game:81", child)
            emit("igdb.game:80", body)
            emit("igdb.game:2", body)
        publish(self.root, "igdb.admissions", 1, "test", generate)
        with snapshot(self.root, "igdb.admissions") as (meta, feed):
            async with session.begin() as db:
                stats, _ = await batch(db, "admissions", meta, feed)
                self.assertEqual(stats, {"changed": 1, "wrong_kind": 1, "missing_parent": 1})
                await db.execute(text("UPDATE mirror_holds SET retried=now()-interval '1 hour'"))
            async with session.begin() as db:
                await batch(db, "admissions", meta, feed)
                stats, _ = await batch(db, "admissions", meta, feed)
                self.assertEqual(stats["changed"], 1)
                edge = (await db.scalars(select(R))).one()
                self.assertEqual((edge.source_id, edge.target_id, edge.relation), (41, 40, "expansion"))
                self.assertEqual((await db.get(E, 40)).attributes["igdb_id"], "80")
                self.assertEqual(await db.scalar(text("SELECT count(*) FROM catalogue_metadata_snapshots")), 2)
                self.assertEqual(await db.scalar(text("SELECT count(*) FROM mirror_holds")), 1)
        for override in (dict(platforms=[34]), dict(themes=[42]), dict(game_type=3), dict(entity_id=7)):
            with self.assertRaises(ValueError):
                decode("igdb.admissions", "igdb.game:80", json.dumps(dict(body, fields=body["fields"] | override)))

    async def test_catalogue_review_requires_recent_retry_and_known_reason(self):
        from core.mirror.health import delivery_health
        session = await self.deployment(URL, 1)
        root = self.root / SCOPE
        publish(root, SCOPE, 1, "test", lambda db, emit: emit("igdb.game:3", fact(steam="333")))
        with snapshot(root, SCOPE) as (meta, feed), patch.dict(
                os.environ, {"MIRROR_ROOT": str(self.root), "MIRROR_STREAMS": "steam", "MIRROR_AUDIT": ""}):
            async with session.begin() as db:
                await batch(db, "steam", meta, feed)
                self.assertEqual((await delivery_health(db))["status"], "degraded")
                await db.execute(text("UPDATE mirror_holds SET since=now()-interval '1 hour', retried=now()-interval '40 minutes'"))
                await batch(db, "steam", meta, feed)
                report = await delivery_health(db)
                self.assertEqual(report["status"], "healthy")
                self.assertEqual(report["details"]["steam"]["catalogue_review"], 1)
                await db.execute(text("UPDATE mirror_holds SET since=now()-interval '4 hours', retried=now()-interval '3 hours'"))
                self.assertEqual((await delivery_health(db))["status"], "degraded")
                await db.execute(text("UPDATE mirror_holds SET reason='wrong_kind', retried=now()"))
                self.assertEqual((await delivery_health(db))["status"], "degraded")

    async def test_health_reports_holds_and_release_drift_and_is_opt_in(self):
        from core.mirror.health import delivery_health
        session = await self.deployment(URL, 1)
        self.root = self.root / SCOPE
        self.send({2: fact()})
        with snapshot(self.root, SCOPE) as (meta, feed):
            async with session.begin() as db:
                await batch(db, "gallery", meta, feed)
        audit = self.root.parent / "audit.json"
        with patch.dict(os.environ, {"MIRROR_ROOT": str(self.root.parent), "MIRROR_STREAMS": "",
                                     "MIRROR_AUDIT": str(audit)}):
            async with session.begin() as db:
                self.assertIsNone(await delivery_health(db))
                os.environ["MIRROR_STREAMS"] = "gallery"
                audit.write_text(json.dumps({"checked": int(time.time()), "failures": []}))
                check = await delivery_health(db)
                self.assertEqual(check["status"], "degraded")
                self.assertEqual(check["details"]["gallery"]["holds"], 1)
                self.assertEqual(check["details"]["gallery"]["sequence_lag"], 0)
                audit.write_text(json.dumps({"checked": int(time.time()), "failures": ["igdb-route"]}))
                self.assertEqual((await delivery_health(db))["status"], "critical")

    async def test_screen_gaps_do_not_overwrite_curated_metadata(self):
        session = await self.deployment(URL, 1)
        async with session.begin() as db:
            row = await db.get(E, 2)
            row.protected_fields = ["name"]
            db.add(I(entity_id=2, namespace="tmdb.movie", external_id="22", source="tmdb"))
        body = dict(op="project", expires=int(time.time()) + 86400, observed=int(time.time()),
                    fields={"name": "Other title", "description": "A first synopsis"})
        for value in ("A first synopsis", "A later synopsis"):
            body["fields"]["description"] = value
            publish(self.root, "tmdb.titles", 1, "test",
                    lambda db, emit: emit("tmdb.movie:22", body), force=True)
            with snapshot(self.root, "tmdb.titles") as (meta, feed):
                async with session.begin() as db:
                    await batch(db, "tmdb", meta, feed)
                    work = await db.get(E, 2)
                    self.assertEqual((work.name, work.description), ("Local 2", "A first synopsis"))
                    self.assertEqual(work.field_sources["description"], "tmdb")

    async def test_film_import_resamples_load_outside_transaction_before_resuming(self):
        from scripts import import_mirror
        from types import SimpleNamespace
        from sqlalchemy import func

        session = await self.deployment(URL, 1)
        root = self.root / "tmdb.films"
        publish(root, "tmdb.films", 1, "test", lambda db, emit: emit("tmdb.movie:1", {"op": "suspend"}))
        async with session.begin() as db:
            database = await db.scalar(select(func.current_database()))
        busy = SimpleNamespace(mode=import_mirror.HeadroomMode.CONSTRAINED)
        free = SimpleNamespace(mode=import_mirror.HeadroomMode.HIGH)
        with (
            patch.dict(os.environ, {"MIRROR_DATABASE": database, "MIRROR_STREAMS": "films"}),
            patch.object(import_mirror, "AsyncSessionLocal", session),
            patch.object(import_mirror.headroom_gate, "snapshot", side_effect=[busy, free, busy]),
            patch.object(import_mirror.headroom_gate, "sample_pg_active", AsyncMock()),
            patch.object(import_mirror.headroom_gate, "note_deferred"),
            patch.object(import_mirror, "apply_batch", AsyncMock(return_value=({}, True))) as apply,
            patch.object(import_mirror.asyncio, "sleep", AsyncMock()) as pause,
        ):
            await import_mirror.run("films", self.root, True, 60)
            pause.assert_awaited_once_with(5)
            apply.assert_awaited_once()
            await import_mirror.run("films", self.root, True, 1)
            apply.assert_awaited_once()

    async def test_lock_timeout_rolls_back_before_retry(self):
        from scripts import import_mirror
        session = await self.deployment(URL, 1)
        error = Exception("busy")
        error.sqlstate = "55P03"
        attempts = []
        async def locked(db, *_):
            attempts.append(db)
            self.assertEqual(await db.scalar(text("select count(*) from private_data")), 1)
            if len(attempts) <= 5:
                await db.execute(text("insert into private_data values(2,'must roll back')"))
                raise DBAPIError(None, None, error)
            return {}, True
        with patch.object(import_mirror, "AsyncSessionLocal", session), patch.object(
                import_mirror, "batch", locked), patch.object(import_mirror.asyncio, "sleep", AsyncMock()):
            self.assertEqual(await import_mirror.apply_batch("steam", {}, None), ({}, True))
        self.assertEqual(len(attempts), 6)
        self.assertIsNot(attempts[0], attempts[1])

    async def test_waiting_parent_is_visible_and_wakes_on_local_admission(self):
        from core.mirror.health import delivery_health
        session = await self.deployment(URL, 1)
        async with session.begin() as db:
            (await db.get(E, 1)).attributes = {"game_class": "remaster"}
        root = self.root / "igdb.editions"
        body = dict(op="project", parent="7", edition="remaster", dates={}, parent_policy="awaiting_platform")
        publish(root, "igdb.editions", 1, "test", lambda db, emit: emit("igdb.game:1", body))
        with snapshot(root, "igdb.editions") as (meta, feed), patch.dict(
                os.environ, {"MIRROR_ROOT": str(self.root), "MIRROR_STREAMS": "editions", "MIRROR_AUDIT": ""}):
            async with session.begin() as db:
                self.assertEqual((await batch(db, "editions", meta, feed))[0], {"waiting_platform": 1})
                report = await delivery_health(db)
                self.assertEqual(report["status"], "healthy")
                self.assertEqual(report["details"]["editions"]["waiting_platform"], 1)
                db.add(I(entity_id=3, namespace="igdb.game", external_id="7", source="igdb"))
            async with session.begin() as db:
                stats, _ = await batch(db, "editions", meta, feed)
                self.assertEqual(stats["changed"], 1)
                self.assertIsNone(await db.scalar(text("select key from mirror_holds")))
                self.assertEqual(await db.scalar(select(R.target_id)), 3)

    async def test_announcement_platform_followup_and_mobile_exclusion(self):
        session = await self.deployment(URL, 1)
        body = dict(op="admit", basis="announcement", observed=int(time.time()), revision=7, image="img",
                    fields=dict(name="New", slug="new", game_type=0, platforms=[], themes=[], summary="Reveal"))
        def row(value):
            return [("igdb.game:80", 1, json.dumps(value))]
        async with session.begin() as db:
            await db.execute(text("ALTER SEQUENCE catalogue_entities_id_seq RESTART WITH 40"))
            self.assertEqual(await project(db, "admissions", row(body), True), {"changed": 1})
            work = await db.get(E, 40)
            self.assertFalse(work.attributes.get("platforms"))
            self.assertIsNone(work.attributes.get("release_date"))
            store = dict(body, basis="steam", fields=dict(body["fields"], platforms=[6]))
            await project(db, "admissions", row(store), True)
            self.assertEqual(work.attributes["platforms"][0]["id"], "6")
            mobile = dict(op="mobile_only", observed=body["observed"], fields=dict(platforms=[39]))
            await project(db, "admissions", row(mobile), True)
            self.assertTrue(work.attributes["mobile_only"])
            with self.assertRaises(ValueError):
                decode("igdb.admissions", "igdb.game:80", json.dumps(dict(mobile, fields=dict(platforms=[6]))))

    async def test_out_of_order_dependency_and_suspended_retry(self):
        session = await self.deployment(URL, 1)
        async with session.begin() as db:
            child = await db.get(E, 1)
            child.attributes = {"game_class": "remaster"}
        def send(body):
            publish(self.root, "igdb.editions", 1, "test",
                    lambda db, emit: emit("igdb.game:1", body), force=True)
        record = dict(op="project", parent="7", edition="remaster", dates={})
        send(record)
        with snapshot(self.root, "igdb.editions") as (meta, feed):
            async with session.begin() as db:
                stats, _ = await batch(db, "editions", meta, feed)
                self.assertEqual(stats, {"missing_parent": 1})
        send(dict(record, parent_policy="dependency"))
        with snapshot(self.root, "igdb.editions") as (meta, feed):
            async with session.begin() as db:
                stats, _ = await batch(db, "editions", meta, feed)
                self.assertEqual(stats, {"outside_parent_scope": 1})
                self.assertIsNone(await db.scalar(text("select key from mirror_holds")))
        send(record)
        with snapshot(self.root, "igdb.editions") as (meta, feed):
            async with session.begin() as db:
                await batch(db, "editions", meta, feed)
        send({"op": "suspend"})
        async with session.begin() as db:
            db.add(I(entity_id=3, namespace="igdb.game", external_id="7", source="igdb"))
        with snapshot(self.root, "igdb.editions") as (meta, feed):
            async with session.begin() as db:
                await batch(db, "editions", meta, feed)
                self.assertIsNone(await db.scalar(text("select key from mirror_holds")))
                self.assertIsNone(await db.scalar(select(R.id)))
        send(record)
        with snapshot(self.root, "igdb.editions") as (meta, feed):
            async with session.begin() as db:
                stats, _ = await batch(db, "editions", meta, feed)
                self.assertEqual(stats, {"changed": 1})
                self.assertEqual((await db.execute(select(R.source_id, R.target_id))).one(), (1, 3))

    async def test_independent_replay_conflicts_and_outage(self):
        a = await self.deployment(URL, 1)
        b = await self.deployment(os.getenv("MIRROR_SECOND_TEST_DATABASE_URL", URL), 3)
        self.send({1: fact(), 2: fact(steam="102"), 3: fact(steam="104"), 5: fact(steam="105")})
        with snapshot(self.root, SCOPE) as (meta, feed):
            async with a.begin() as db:
                rows = feed.execute("SELECT key,seq,body FROM records").fetchall()
                result = await project(db, "steam", rows, False)
                self.assertEqual(result, {"changed": 1, "wrong_kind": 1, "conflicting_binding": 1,
                                          "outside_local_catalogue": 1})
            with self.assertRaises(RuntimeError):
                async with a.begin() as db:
                    await batch(db, "steam", meta, feed)
                    raise RuntimeError("interrupted commit")
            async with a.begin() as db:
                self.assertIsNone(await db.scalar(text("SELECT cursor FROM mirror_delivery")))
                self.assertIsNone(await db.scalar(select(I.entity_id).where(I.external_id == "101")))
            async with b.begin() as db:
                await batch(db, "steam", meta, feed)
            old = meta
        for i in range(3):
            self.send({1: fact(str(i)), 2: fact(steam="102"), 3: {"op": "suspend"}, 5: fact(steam="105")})
            with snapshot(self.root, SCOPE) as (meta, feed), self.subTest(i=i):
                async with b.begin() as db:
                    await batch(db, "steam", meta, feed)
        self.assertFalse(artifact(self.root, old).exists())
        with snapshot(self.root, SCOPE) as (meta, feed):
            for session, target in ((a, 1), (b, 3)):
                for stream in ("gallery", "steam"):
                    async with session.begin() as db:
                        await batch(db, stream, meta, feed)
                    async with session.begin() as db:
                        self.assertEqual(await batch(db, stream, meta, feed), ({}, True))
                async with session.begin() as db:
                    self.assertEqual(await db.scalar(select(I.entity_id).where(I.external_id == "101")), target)
                    self.assertIsNone(await db.scalar(select(I.entity_id).where(I.external_id == "104")))
                    self.assertEqual(await db.scalar(text("SELECT count(*) FROM mirror_holds WHERE stream='steam'")), 1)
                    self.assertEqual((await db.get(E, target)).attributes["artwork"], ["curated"])
                    self.assertEqual(await db.scalar(text("SELECT note FROM private_data")), "private")
                    db.add(I(entity_id=4 if target == 1 else 1, namespace="igdb.game", external_id="5", source="igdb"))
                with self.assertRaises(ValueError):
                    async with session.begin() as db:
                        await batch(db, "steam", old, feed)
                async with session.begin() as db:
                    stats, done = await batch(db, "steam", meta, feed)
                    self.assertFalse(done)
                    self.assertEqual(stats, {"conflicting_binding": 1} if target == 1 else {"changed": 1})

"""Replay beta's private worker modules with synthetic data only. See ops/preview/incremental/README.md."""
import importlib
import asyncio
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from starlette.testclient import TestClient

import test_game_edition_sources_pg as fixture
from core import game_read_model, game_public_detail, quick_local, related_read_model
from core.game_local_browse import browse_preview, local_search
from core.read_models import read_document
from models.catalogue import CatalogueEntity, CatalogueIdentity

if sys.platform == 'win32':
    # The replay calls process_batch directly. Only the Linux CLI wrapper uses flock.
    from types import ModuleType
    sys.modules.setdefault('fcntl', ModuleType('fcntl'))
# Load the receiver and its staging module from the live receiver release.
# Impact projection has a separate, newer local.py and projection.py.
workers = Path(__file__).resolve().parents[2] / "vps-mirrors" / "installed"
sys.path.insert(0, str(workers / "anylist-local-igdb-v1"))
import receive
import staging
sys.path.pop(0)
sys.path.insert(0, str(workers / "anylist-igdb-local-323"))
import edges
import local
import impact_publish
sys.path.pop(0)


class InboxLifetime(unittest.IsolatedAsyncioTestCase):
    async def test_checksum_only_cover_update_preserves_clock_and_real_conflicts(self):
        from projection import evaluate
        pic = {"game": 19, "image_id": "abc"}
        prior = (pic, 90, "old", False)
        for patch, held in ((pic, False), (dict(pic, game=20), True),
                            (dict(pic, image_id="def"), True), ({"game":19}, True)):
            result = evaluate(("covers", 4), {}, prior, [(2, dict(patch, checksum="new"))])
            self.assertEqual("ambiguous_order" in result["reasons"], held)
            self.assertEqual((result["data"], result["stamp"], result["checksum"]), (pic,90,"old"))

    async def test_retention_counts_callbacks_across_sparse_revisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inbox.db"
            receive.initialize(path)
            with closing(sqlite3.connect(path)) as db:
                staging.prepare(db)
                now = time.time_ns() // 1000000
                with db:
                    db.executemany("INSERT INTO arrival VALUES(?,?,'games',1,'update',0,?)",
                                   ((i, now, now) for i in range(1,50001)))
                    db.execute("UPDATE clock SET revision=120000")
                receive.accept(path,"games","update",2,set(),{"id":2,"name":"Next"})
                self.assertEqual(staging.drain(path),1)
                self.assertEqual(db.execute("SELECT count(*),min(revision),max(revision) FROM arrival").fetchone(),
                                 (50000,2,120001))

    async def test_gap_observations_never_forge_callbacks_or_replace_later_events(self):
        sys.path.insert(0, str(workers.parent / "delivery"))
        sys.path.insert(0, str(workers / "anylist-igdb-local-323"))
        try:
            import gap_replay
            import gap_capture
        finally:
            del sys.path[:2]
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE facts(endpoint,native,body);
                CREATE TABLE work(endpoint,native);
                CREATE TABLE source_change(endpoint,native,revision,first_at,latest_at,operations,receipts,facts);
                CREATE TABLE observation(endpoint,native,data,stamp,checksum,blocked,revision);
                CREATE TABLE evidence(endpoint,native,revision,op,fields);
                CREATE TABLE gap_recovery(endpoint,native,revision,observed,checksum);
                CREATE TABLE clock(seq,revision);
                INSERT INTO clock VALUES(1,324200);
                CREATE TABLE arrival(revision);
                ATTACH ':memory:' AS baseline;
                CREATE TABLE baseline.games(id,facts);
            """)
            row = dict(id=19,name="Recovered",game_type=0,platforms=[6],checksum="ok",updated_at=gap_capture.START)
            with self.assertRaises(ValueError):
                gap_capture.save(db,"games",[dict(row,updated_at=gap_capture.END+1)],0)
            with self.assertRaises(ValueError):
                gap_capture.save(db,"covers",[dict(id=4,game=10,checksum="test")],0,{4:{19}})
            self.assertEqual(gap_capture.save(db,"games",[row],0),19)
            self.assertEqual(gap_replay.decide(db,"games",19,row),"queue")
            with db:
                gap_replay.enqueue(db,"games",19,row)
            self.assertEqual(db.execute("SELECT count(*) FROM arrival").fetchone(),(0,))
            self.assertEqual(db.execute("SELECT revision FROM gap_recovery").fetchone(),(324201,))
            self.assertEqual(gap_replay.decide(db,"games",19,row),"live_pending")
            db.execute("DELETE FROM source_change")
            db.execute("INSERT INTO observation VALUES('games',19,'{}',0,'new',0,324202)")
            self.assertEqual(gap_replay.decide(db,"games",19,row),"newer_or_blocked")

    async def test_cover_index_matches_fallback_and_rechecks_live_block(self):
        import runpy
        sub = runpy.run_path(str(workers.parent / "delivery/impact_subscriber.py"))
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                ATTACH ':memory:' AS rev;
                ATTACH ':memory:' AS baseline;
                CREATE TABLE baseline.games(id,facts);
                CREATE TABLE rev.edge(t,k,g);
                CREATE TABLE impact(game,epoch);
                CREATE TABLE work(endpoint,native);
                CREATE TABLE source_change(endpoint,native);
                CREATE TABLE observation(endpoint,native,revision,stamp,checksum,blocked,scope,data);
                CREATE TABLE unresolved(endpoint,native);
                INSERT INTO impact VALUES(1,3);
                INSERT INTO baseline.games VALUES(1,'{"cover":{"id":17}}');
                INSERT INTO observation VALUES('covers',17,2,100,'c',0,'dependency','{"game":1,"image_id":"abc"}');
            """)
            db.execute("INSERT INTO rev.edge VALUES(?,17,1)",(edges.TYPES.index("covers"),))
            db.commit()
            expected = impact_publish.snapshot_local(db,1)
            self.assertEqual(expected[0],"cover_only")
            sub["index_covers"](db)
            db.execute("DETACH baseline")
            self.assertEqual(impact_publish.snapshot_local(db,1), expected)
            db.execute("UPDATE observation SET blocked=1")
            self.assertEqual(impact_publish.snapshot_local(db,1)[0],"noop")

    async def test_timeout_keeps_only_the_failed_epoch_pending(self):
        from unittest.mock import AsyncMock, patch
        from sqlalchemy.exc import DBAPIError
        timeout = Exception("canceling statement due to statement timeout")
        timeout.sqlstate = "57014"
        failure = DBAPIError(None, None, timeout)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE impact(game,epoch,first_at);
                INSERT INTO impact VALUES(1,4,0),(2,5,0);
                CREATE TABLE observation(endpoint,native,revision);
                CREATE TABLE impact_receipt(game PRIMARY KEY,epoch,obs_rev,checked);
            """)
            ok = ("unchanged", set(), set())
            with (patch.object(impact_publish, "snapshot_local", side_effect=lambda _,g: ("ready",g+3,1,{})),
                  patch.object(impact_publish, "apply_one", AsyncMock(side_effect=[failure,ok,failure,failure,ok]))):
                for _ in range(3):
                    self.assertEqual((await impact_publish.process_batch(None,None,db))["statement_timeout"],1)
                    self.assertEqual(db.execute("SELECT game FROM impact_receipt").fetchall(), [(2,)])
                self.assertEqual(db.execute("SELECT attempts FROM impact_timeout").fetchone(), (3,))
                await impact_publish.process_batch(None,None,db)
                self.assertFalse(db.execute("SELECT game FROM impact_timeout").fetchall())
                self.assertEqual(db.execute("SELECT count(*) FROM impact_receipt").fetchone(), (2,))

    async def test_private_receipts_do_not_advance_another_deployment(self):
        import runpy
        sub = runpy.run_path(str(workers.parent / "delivery/impact_subscriber.py"))
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox.db"
            with closing(sqlite3.connect(inbox)) as db:
                db.executescript("""
                    CREATE TABLE generation(epoch);
                    INSERT INTO generation VALUES(4);
                    CREATE TABLE impact(game,epoch,first_at);
                    INSERT INTO impact VALUES(1,4,0);
                    CREATE TABLE observation(endpoint,native,revision);
                    CREATE TABLE impact_receipt(game,epoch,obs_rev,checked);
                    INSERT INTO impact_receipt VALUES(1,4,0,1);
                    CREATE TABLE impact_hold(game,epoch,reason,checked);
                    CREATE TABLE impact_review_history(game,epoch,reason,checked,resolved);
                    INSERT INTO impact_review_history VALUES(1,3,'parent_review',1,2);
                """)
            for name in (sub["BETA"], "anylist_test_second", "anylist_test_third"):
                with closing(sqlite3.connect(":memory:", uri=True)) as db:
                    beta = name == sub["BETA"]
                    sub["initialize"](db, inbox, name, migrate=beta)
                    self.assertEqual(sub["verify"](db, name), 4)
                    with self.assertRaises(ValueError):
                        sub["verify"](db, "wrong")
                    with self.assertRaises(sqlite3.OperationalError):
                        db.execute("DELETE FROM incoming.impact")
                    db.rollback()
                    self.assertEqual(db.execute("SELECT count(*) FROM impact_review_history").fetchone(), (int(beta),))
                    with unittest.mock.patch.object(impact_publish, "snapshot_local", return_value=("noop",4,0,None)):
                        self.assertEqual((await impact_publish.process_batch(None, None, db))["noop"], int(not beta))
                        self.assertFalse(await impact_publish.process_batch(None, None, db))
                    self.assertEqual(db.execute("SELECT checked FROM incoming.impact_receipt").fetchone(), (1,))
                    db.execute("UPDATE subscriber SET epoch=5")
                    with self.assertRaises(ValueError):
                        sub["verify"](db, name)
                    db.execute("DROP TABLE main.impact_hold")
                    with self.assertRaises(ValueError):
                        sub["verify"](db, name)

    async def test_exact_parent_and_alias_do_not_authorize_moves(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        child = SimpleNamespace(id=1)
        parent = SimpleNamespace(id=2, kind="game", attributes={"igdb_id": "74", "game_class": "remake"})
        edge = SimpleNamespace(target_id=2, relation="dlc", attributes={"source_active": True})
        self.assertTrue(impact_publish.same_parent(parent, 74, child, "dlc", [edge]))
        self.assertFalse(impact_publish.same_parent(parent, 75, child, "dlc", [edge]))
        self.assertFalse(impact_publish.same_parent(parent, 74, child, "dlc", [edge, edge]))
        edge.attributes["source_active"] = False
        self.assertFalse(impact_publish.same_parent(parent, 74, child, "dlc", [edge]))
        alias = SimpleNamespace(source="igdb", evidence={"cross_reference": {
            "namespace": "igdb.game", "external_id": "74"}})
        info = {"data": {"version_parent": 74}}
        primary = SimpleNamespace(entity_id=2)
        with patch.object(impact_publish.catalogue, "resolve_identity", AsyncMock(return_value=primary)):
            self.assertTrue(await impact_publish.verified_alias(None, parent, alias, info))
            primary.entity_id = 1
            self.assertFalse(await impact_publish.verified_alias(None, parent, alias, info))

    async def test_review_preserves_history_and_never_acks_a_newer_epoch(self):
        from unittest.mock import AsyncMock, patch

        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE impact(game PRIMARY KEY,epoch,first_at);
                CREATE TABLE impact_receipt(game PRIMARY KEY,epoch,obs_rev,checked);
                CREATE TABLE observation(endpoint,native,revision);
                CREATE TABLE impact_hold(game PRIMARY KEY,epoch,reason,checked);
                INSERT INTO impact VALUES(1,2,1),(2,5,1);
                INSERT INTO impact_receipt VALUES(1,2,4,0),(2,4,3,0);
                INSERT INTO observation VALUES('games',1,4),('games',2,3);
                INSERT INTO impact_hold VALUES(1,2,'identity_review',0),(2,4,'parent_review',0);
            """)
            with (patch.object(impact_publish, "snapshot_local", return_value=("ready", 2, 4, {"scope":"eligible"})),
                  patch.object(impact_publish, "apply_one", AsyncMock(return_value=("version_alias", set(), set())))):
                stats = await impact_publish.process_batch(None, None, db, review=True)
                self.assertEqual(stats["version_alias"], 1)
                self.assertEqual(db.execute("SELECT game,epoch FROM impact_hold").fetchall(), [(2,4)])
                self.assertEqual(db.execute("SELECT game,epoch FROM impact_review_history").fetchall(), [(1,2)])
                self.assertEqual(db.execute("SELECT epoch FROM impact_receipt WHERE game=2").fetchone(), (4,))

    async def test_wal_survives_last_transient_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'receipts.db'
            receive.initialize(path)
            async with staging.lifetime(path, asyncio.Event())(None):
                with closing(sqlite3.connect(path)) as writer, writer:
                    writer.execute('update clock set revision=revision+1')
                for suffix in ('-wal', '-shm'):
                    self.assertTrue(Path(str(path) + suffix).exists())
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as reader:
                    self.assertEqual(reader.execute('select revision from clock').fetchone(), (1,))


class IncrementalReplay(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.EditionSourceTests.asyncSetUp
    cleanup = fixture.EditionSourceTests.cleanup
    install_read_model = fixture.EditionSourceTests.install_read_model

    def test_release_stamp_never_invents_a_day(self):
        stamp = 1861833600  # 2028-12-31 UTC
        patch = impact_publish.release_patch
        self.assertEqual(patch({}, {}, set(), stamp)['release_date'], '2028')
        self.assertEqual(patch({}, {}, set(), stamp)['release_date_precision'], 'year')
        self.assertFalse(patch({}, {}, set(), None))
        self.assertFalse(patch({'release_date': '2028-02-13'}, {}, set(), stamp))
        self.assertFalse(patch({'release_date_evidence': 'release_dates'}, {}, set(), stamp))
        self.assertFalse(patch({}, {'attributes.release_date': 'steam'}, set(), stamp))
        self.assertFalse(patch({}, {}, {'attributes.release_quarter'}, stamp))

    async def test_delivery_to_prepared_pages(self):
        await self.install_read_model()

        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for name in ('mt114_related_detail_sources', 'mt144_quick_title_prefixes'):
                    importlib.import_module('migrations.versions.' + name).upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        gid = 1742
        old, new = 'Elden fixture', 'Orchard Voyager'
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, self.base)
            work.field_sources = {'name': 'igdb'}
            work.attributes = {**work.attributes, 'igdb_id': gid, 'platforms': [{'id': 6, 'name': 'PC'}],
                               'rating_count': 300, 'release_date': '2020-01-01'}
            db.add(CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id=str(gid), source='igdb'))
        self.assertTrue(await game_read_model.build(self.engine, self.base))
        self.assertTrue(await related_read_model.build(self.engine, self.base, game=True))
        async with self.Session.begin() as db:
            await game_public_detail._facts(db, await db.get(CatalogueEntity, self.base), prepare=True)

        async def verify(title):
            async with self.Session() as db:
                preview = await browse_preview(db, dict(q=title, genres=[], platforms=[], start=None, end=None), 4)
                self.assertEqual([card['title'] for card in preview['rows']], [title])
                rows = await quick_local.title_candidates(db, title, ('game',))
                self.assertEqual([(r.native, r.name) for r in rows], [(str(gid), title)])
                original = await read_document(db, game_read_model.key(self.base), allow_stale=False)
                public = await read_document(db, game_public_detail.key(self.base), allow_stale=False)
                related = await read_document(db, related_read_model.document_key(True, self.base), allow_stale=False)
                self.assertEqual(original.payload['primary']['title'], title)
                self.assertEqual(public.payload['title'], title)
                self.assertIsNotNone(related)
                return original.revision, public.revision, related.revision

        before = await verify(old)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source, index, inbox = (root / f for f in ('games.db', 'index.db', 'receipts.db'))
            now = int(time.time())
            base = dict(id=gid, name=old, game_type=0, platforms=[6], updated_at=now-20, checksum='old')
            with closing(sqlite3.connect(source)) as db, db:
                db.execute('create table games(id integer primary key, facts text)')
                db.execute('insert into games values (?,?)', (gid, json.dumps(base)))
            # Windows cannot fsync the read-only descriptor used by the Linux index builder.
            if sys.platform == 'win32':
                from unittest.mock import patch
                with patch('edges.os.fsync'):
                    edges.build(source, index)
            else:
                edges.build(source, index)
            headers = {'x-secret': 'x'*48, 'x-endpoint': 'games', 'x-operation': 'update', 'user-agent': 'IGDB-Webhook-Bot'}
            with TestClient(receive.build(inbox, b'x'*48)) as client:
                event = dict(base, name=new, updated_at=now-1, checksum='new', first_release_date=1861833600)
                for _ in range(2):
                    self.assertEqual(client.post('/hooks/igdb/games/update', json=event, headers=headers).status_code, 200)
                self.assertEqual(staging.drain(inbox), 1)
                with closing(sqlite3.connect(inbox.as_uri(), uri=True)) as db:
                    local.setup(db, source, index)
                    local.run(db)
                    # Earlier dependency work must not hold up a new direct update.
                    with db:
                        db.executemany('insert into impact values (?,1,1)', [(n,) for n in range(10, 20)])
                    stats = await impact_publish.process_batch(self.Session, self.engine, db, limit=4, pg_limit=4)
                    print(dict(stats))
                    self.assertEqual(stats['updated'], 1)
                    self.assertEqual((await impact_publish.process_batch(self.Session, self.engine, db))['noop'], 7)
                    self.assertFalse(await impact_publish.process_batch(self.Session, self.engine, db))
                async with self.Session() as session:
                    attrs = (await session.get(CatalogueEntity, self.base)).attributes
                    self.assertEqual((attrs['release_date'], attrs['release_date_precision']), ('2028', 'year'))
                after = await verify(new)
                self.assertTrue(all(b > a for a, b in zip(before, after)))
                for query in (new, old):
                    results = await local_search(self.Session, query)
                    self.assertIn((str(gid), new), [(r['external_id'], r['name']) for r in results])


if __name__ == '__main__':
    unittest.main()

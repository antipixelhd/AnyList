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
                event = dict(base, name=new, updated_at=now-1, checksum='new')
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
                after = await verify(new)
                self.assertTrue(all(b > a for a, b in zip(before, after)))
                for query in (new, old):
                    results = await local_search(self.Session, query)
                    self.assertIn((str(gid), new), [(r['external_id'], r['name']) for r in results])


if __name__ == '__main__':
    unittest.main()

import json
import sqlite3
import unittest

import test_games_pg as fixture
from sqlalchemy import select
from core.igdb_publication import Evidence, index_capture
from models.catalogue import CatalogueEntity, CatalogueIdentity
from scripts.publish_igdb_media import publish
from scripts.publish_igdb_links import build


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE games(id INTEGER,facts TEXT);
            CREATE TABLE observation(endpoint TEXT,native INTEGER,blocked INTEGER,scope TEXT,data TEXT);
            CREATE TABLE work(endpoint TEXT,native INTEGER);
            CREATE TABLE source_change(endpoint TEXT,native INTEGER);
            CREATE TABLE unresolved(endpoint TEXT,native INTEGER,reason TEXT);
        """)
        index_capture(self.db, self.db, "v1")

    def observe(self, endpoint, key, data):
        self.db.execute(
            "INSERT INTO observation(endpoint,native,blocked,scope,data) VALUES(?,?,0,?,?)",
            (endpoint, key, "eligible", json.dumps(data)),
        )

    def test_import_links_keep_parent_apps_separate_and_prefer_current_evidence(self):
        for game in [
            {'id': 1, 'name': 'Original', 'game_type': 0},
            {'id': 2, 'name': 'Edition', 'game_type': 3, 'version_parent': 1},
            {'id': 3, 'name': 'Update', 'game_type': 14, 'parent_game': 1},
            {'id': 4, 'name': 'Former edition', 'game_type': 3, 'version_parent': 1},
        ]:
            self.db.execute('INSERT INTO games VALUES(?,?)', (game['id'], json.dumps(game)))
        self.observe('games', 4, {'id': 4, 'name': 'Remake', 'game_type': 8})
        self.db.execute("INSERT INTO binding VALUES(10,1,'123'),(11,2,'456')")
        build(self.db, self.db, self.db, self.db)
        self.assertEqual(self.db.execute('SELECT * FROM links ORDER BY id').fetchall(),
                         [(2, 'Edition', 1), (3, 'Update', None)])
        self.assertEqual(self.db.execute('SELECT * FROM apps').fetchall(), [(1, '123')])

    def test_unknown_empty_and_new_image(self):
        project = Evidence(self.db, self.db).project
        self.assertEqual(project(1, {})[0]["igdb_artwork_state"], "partial")
        self.assertEqual(project(1, {"id": 1})[0]["igdb_artwork_state"], "empty")
        self.observe("games", 1, {"artworks": [2]})
        self.assertEqual(project(1, {"id": 1})[0]["igdb_artwork_state"], "partial")
        self.observe(
            "artworks",
            2,
            {"image_id": "scene", "game": 1, "width": 1920, "height": 1080},
        )
        self.observe(
            "artworks",
            3,
            {
                "image_id": "logo",
                "game": 1,
                "width": 1920,
                "height": 1080,
                "image_type": 5,
            },
        )
        attrs, _ = Evidence(self.db, self.db).project(1, {"id": 1})
        self.assertEqual(attrs["igdb_artwork_state"], "available")
        self.assertEqual(attrs["artwork"], attrs["scene_artwork"])
        self.assertEqual(len(attrs["artwork"]), 1)
        self.assertIn("scene.jpg", attrs["artwork"][0])

    def test_independent_steam_proof_needs_current_membership_and_unique_owner(self):
        from scripts.publish_mirror import reviewed_steam

        self.observe("games", 1, {"game_type": 0, "external_games": [11]})
        self.observe("external_games", 11, {"game": 1, "external_game_source": 1, "uid": "123"})
        self.db.executescript("""
            ALTER TABLE observation ADD COLUMN stamp INTEGER DEFAULT 100;
            ALTER TABLE observation ADD COLUMN checksum TEXT DEFAULT 'ok';
            CREATE TABLE field_time(endpoint,native,field,stamp);
            INSERT INTO field_time VALUES('games',1,'external_games',100);
            INSERT INTO unresolved VALUES('games',1,'verify_membership'),('games',1,'verify_cover');
        """)
        def app():
            return reviewed_steam(Evidence(self.db, self.db), 1)
        self.assertEqual(app(), "123")
        for sql in ("UPDATE field_time SET stamp=99",
                    "UPDATE observation SET blocked=1 WHERE endpoint='external_games'",
                    "UPDATE observation SET checksum='' WHERE endpoint='external_games'",
                    "INSERT INTO unresolved VALUES('games',1,'ambiguous_order')",
                    "INSERT INTO work VALUES('external_games',11)",
                    "INSERT INTO binding VALUES(11,2,'456')",
                    "INSERT INTO binding VALUES(22,2,'123')",
                    "UPDATE observation SET data=json_set(data,'$.version_parent',4) WHERE endpoint='games'"):
            with self.subTest(sql=sql):
                self.db.execute("SAVEPOINT change")
                self.db.execute(sql)
                self.assertIsNone(app())
                self.db.execute("ROLLBACK TO change")
                self.db.execute("RELEASE change")
        self.assertEqual(app(), "123")

        other = {"game": 1, "external_game_source": 14, "uid": "abc"}
        self.observe("external_games", 12, other)
        self.db.execute("UPDATE observation SET data=json_set(data,'$.external_games[1]',12) WHERE endpoint='games'")
        self.db.execute("ALTER TABLE unresolved ADD COLUMN evidence TEXT")
        self.db.execute("INSERT INTO unresolved VALUES('external_games',12,'missing_checksum',NULL)")
        for events, expected in (([[1, other], [2, other]], "123"), ([[4, other]], None),
                                 ([[1, dict(other, external_game_source=1)]], None),
                                 ([[1, dict(other, game=2)]], None), ([[2, dict(other, uid="xyz")]], None),
                                 ([], None)):
            self.db.execute("UPDATE unresolved SET evidence=? WHERE native=12", (json.dumps(events),))
            self.assertEqual(app(), expected)
        self.db.execute("UPDATE unresolved SET evidence=? WHERE native=12", (json.dumps([[2, other]]),))
        self.db.execute("INSERT INTO work VALUES('external_games',12)")
        self.assertIsNone(app())

    def test_move_requires_parent_and_no_competing_owner(self):
        self.db.execute("INSERT INTO binding VALUES(11468,6880,'286690')")
        self.observe(
            "external_games",
            11468,
            {"game": 80853, "uid": "286690", "external_game_source": 1},
        )
        project = Evidence(self.db, self.db).project
        self.assertFalse(project(6880, {"id": 6880})[1])
        self.assertFalse(project(80853, {"id": 80853})[1])
        self.observe("games", 80853, {"external_games": [11468]})
        self.assertEqual(project(80853, {"id": 80853})[1], {"286690"})
        self.db.execute("INSERT INTO binding VALUES(123,456,'286690')")
        self.assertFalse(project(80853, {"id": 80853})[1])


@unittest.skipUnless(fixture.URL, "Requires disposable Games PostgreSQL")
class PublicationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.GamesDatabaseTests.asyncSetUp
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def test_sparse_steam_backloggd_and_publisher_rows(self):
        attrs = dict(
            igdb_artwork_state="available",
            artwork=["scene"],
            scene_artwork=["scene"],
            artwork_policy_version=5,
        )
        async with self.Session() as db, db.begin():
            for n in range(3):
                game = CatalogueEntity(
                    kind="game",
                    name="Sparse",
                    attributes={
                        "game_class": "game",
                        **({"artwork_policy_version": 5} if n == 2 else {}),
                    },
                    protected_fields=["attributes.scene_artwork"] if n == 1 else [],
                )
                db.add(game)
                await db.flush()
                db.add(
                    CatalogueIdentity(
                        entity_id=game.id,
                        namespace="igdb.game",
                        external_id=str(80000 + n),
                        source="steam" if n == 0 else "igdb",
                    )
                )
                if n == 0:
                    db.add(
                        CatalogueIdentity(
                            entity_id=game.id,
                            namespace="steam.app",
                            external_id="90000",
                            source="steam",
                        )
                    )
        rows = {
            "80000": (attrs, {"90001"}),
            "80001": (attrs, {"90000"}),
            "80002": (attrs, {"90002"}),
        }
        async with self.Session() as db, db.begin():
            result = await publish(db, rows, True)
            self.assertEqual(result["bindings"], 1)
            self.assertEqual(result["conflict"], 1)
        async with self.Session() as db, db.begin():
            again = await publish(db, rows, True)
            self.assertFalse(again["gallery_updates"])
            self.assertFalse(again["bindings"])
            games = list(
                await db.scalars(
                    select(CatalogueEntity)
                    .where(CatalogueEntity.name == "Sparse")
                    .order_by(CatalogueEntity.id)
                )
            )
            self.assertTrue(all(g.attributes["artwork"] == ["scene"] for g in games))
            self.assertNotIn("scene_artwork", games[1].attributes)
            self.assertEqual(games[2].attributes["scene_artwork"], ["scene"])

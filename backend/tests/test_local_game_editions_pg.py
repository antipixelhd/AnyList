"""Edition cards use explicit local evidence, independent of storefront ownership."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from sqlalchemy import literal, select, true

import test_games_pg as fixture
from core.catalogue_normalize import normalize_igdb
from core.config import settings
from core.game_edition_publication import edition_links, publish_editions
from core.game_editions import GameEditions
from core.game_read_model import with_overview_editions
from models.catalogue import CatalogueEntity as E, CatalogueIdentity as I, CatalogueRelationship as R


class MirrorTests(unittest.TestCase):
    def test_reverse_and_forward_links_obey_current_parent_and_exclusions(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE games(id INTEGER,facts TEXT);
            CREATE TABLE observation(endpoint TEXT,native INTEGER,blocked INTEGER,scope TEXT,data TEXT);
        """)
        base = dict(id=495, name='Metro 2033', game_type=0, first_release_date=1268697600, remasters=[80853], expanded_games=[80])
        redux = dict(id=80853, name='Metro 2033 Redux', game_type=9, first_release_date=1408924800, parent_game=495)
        expanded = dict(id=80, name='Expanded', game_type=10, parent_game=495)
        for row in (base, redux, expanded):
            db.execute('INSERT INTO games VALUES(?,?)', (row['id'], json.dumps(row)))
        expected = {('80853', '495', 'remaster'), ('80', '495', 'expanded_game')}
        links = edition_links(db, db, [495])
        self.assertEqual(set(links), expected)
        self.assertEqual(links['80853', '495', 'remaster'],
                         {'edition_day': '2014-08-25', 'original_day': '2010-03-16'})
        self.assertEqual(edition_links(db, db, [80853, 80], children_only=True), links)
        db.execute("""INSERT INTO observation VALUES('games',80853,0,'eligible','{"parent_game":999}')""")
        db.execute("""INSERT INTO observation VALUES('games',80,1,'eligible','{}')""")
        self.assertFalse(edition_links(db, db, [495, 80853, 80]))
        expanded['parent_game'] = dict(id=495, name='Metro 2033', game_type=0)
        doc = normalize_igdb(expanded)
        self.assertEqual(doc['relationships'][0]['attributes']['edition_type'], 'expanded_game')
        self.assertEqual(doc['work']['attributes']['igdb_parent_game'], '495')
        self.assertEqual(normalize_igdb({**base, 'remasters': [], 'expanded_games': [expanded]})
                         ['relationships'][0]['relation'], 'version')


@unittest.skipUnless(fixture.URL, 'Requires disposable games PostgreSQL')
class LocalEditionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.GamesDatabaseTests.asyncSetUp
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def test_standalone_and_inline_share_eligibility_and_deduplicate(self):
        async with self.Session() as db:
            base = await db.get(E, self.base)
            base.attributes = dict(game_class='game', release_date='2010-03-16', igdb_id='495')
            db.add(I(entity_id=self.base, namespace='igdb.game', external_id='495', source='igdb'))

            async def add(title, kind='remaster', relation='remaster', **attrs):
                child = E(kind='game', name=title, attributes={'game_class': kind,
                          'release_date': '2014-08-25', **attrs})
                db.add(child)
                await db.flush()
                db.add(R(source_id=child.id, target_id=self.base, provider='igdb', relation=relation,
                         attributes={'edition_type': kind} if relation == 'version' else {}))
                return child.id

            redux = await add('Metro 2033 Redux')
            await add('Remake', 'remake', 'remake')
            await add('Expanded', 'expanded_game', 'version')
            await add('Wrong type', 'remake')
            await add('Future', release_date='2999-01-01')
            await add('Same day', release_date='2010-03-16')
            await add('Unknown', release_date=None)
            await add('Mobile', mobile_only=True)
            await add('Phone platforms', platforms=[{'id': 34}, {'name': 'iOS'}])
            await add('Conflicting', igdb_parent_game='777')
            await add('Premium', version_parent=495)
            ambiguous = await add('Ambiguous')
            db.add(R(source_id=ambiguous, target_id=self.unknown, provider='igdb', relation='remaster'))
            db.add(I(entity_id=redux, namespace='igdb.game', external_id='80853', source='igdb'))
            await db.commit()

        async def verify():
            with patch.object(settings, 'local_igdb_available', True):
                result = await GameEditions(self.Session).read(self.base)
            cards = result['editions']
            self.assertEqual([row['title'] for row in cards], ['Metro 2033 Redux', 'Remake', 'Expanded'])
            document = select(literal(1).label('revision')).subquery()
            query = select(E.id).select_from(E).join(document, true()).where(E.id == self.base)
            async with self.Session() as db:
                row = (await db.execute(with_overview_editions(query, document, local_igdb=True))).one()
                self.assertEqual(row.overview_editions, cards)

        await verify()
        links = {('80853', '495', 'remaster'): {'edition_day': '2014-08-25'}}
        async with self.Session() as db, db.begin():
            self.assertEqual(await publish_editions(db, links, False), {'new_remaster': 1})
            self.assertEqual(await publish_editions(db, links, True), {'new_remaster': 1})
            self.assertFalse(await publish_editions(db, links, True))
        await verify()

    async def test_mirror_repairs_missing_edge_without_rebinding_or_requiring_steam(self):
        async with self.Session() as db, db.begin():
            original = await db.get(E, self.base)
            original.attributes = {'game_class': 'game', 'release_date': '2010'}
            edition = E(kind='game', name='Independent release',
                        attributes={'game_class': 'expanded_game', 'release_date': '2014'})
            db.add(edition)
            await db.flush()
            db.add_all([I(entity_id=cid, namespace='igdb.game', external_id=native, source='igdb')
                        for cid, native in [(self.base, '495'), (edition.id, '80')]])
        links = {('80', '495', 'expanded_game'): {'original_day': '2010-03-16', 'edition_day': '2014-08-25'}}
        with patch.object(settings, 'local_igdb_available', True):
            service = GameEditions(self.Session)
            self.assertEqual((await service.read(self.base))['editions'], [])
            async with self.Session() as db, db.begin():
                self.assertEqual(await publish_editions(db, links, True), {'new_expanded_game': 1})
            self.assertEqual((await service.read(self.base))['editions'], [
                {'id': edition.id, 'title': edition.name, 'poster': None, 'year': 2014}])
            async with self.Session() as db, db.begin():
                bindings = (await db.execute(select(I.entity_id, I.namespace, I.external_id).where(
                    I.entity_id.in_([self.base, edition.id])))).all()
                self.assertCountEqual(bindings, [(self.base, 'steam.app', '1245620'),
                                                (self.base, 'igdb.game', '495'), (edition.id, 'igdb.game', '80')])
                edge = await db.scalar(select(R).where(R.source_id == edition.id))
                edge.attributes = {**edge.attributes, 'source_active': False}
            async with self.Session() as db, db.begin():
                self.assertFalse(await publish_editions(db, links, True))
            self.assertEqual((await service.read(self.base))['editions'], [])

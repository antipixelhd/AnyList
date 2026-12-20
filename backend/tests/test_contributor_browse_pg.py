import unittest
from types import SimpleNamespace
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text, update

import test_statistics_pg as fixture
from dependencies import get_optional_user_or_api_key
from models import GlobalSettings
from models.catalogue import CatalogueCredit, CatalogueEntity


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class ContributorBrowseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)
        self.app.dependency_overrides[get_optional_user_or_api_key] = lambda: self.viewer
        async with self.Session() as db:
            people = {
                'actor': CatalogueEntity(kind='person', name='Screen Actor', attributes={'birthday': '1980-11-27'}),
                'crew': CatalogueEntity(kind='person', name='Screen Director', attributes={'birthday': '1980-11-27'}),
                'unranked': CatalogueEntity(kind='person', name='Unranked Actor', attributes={'birthday': '1990-11-27'}),
                'partial': CatalogueEntity(kind='person', name='Partial Date', attributes={'birthday': '1980-11'}),
                'composer': CatalogueEntity(kind='person', name='Composer', attributes={'known_for_department': 'Sound'}),
                'sound': CatalogueEntity(kind='person', name='Sound Designer', attributes={'known_for_department': 'Sound'}),
                'game': CatalogueEntity(kind='person', name='Game Developer', attributes={'birthday': '1980-11-27'}),
                'adult': CatalogueEntity(kind='person', name='Restricted Actor', attributes={'birthday': '1980-11-27'}),
                'studio': CatalogueEntity(kind='organization', name='Shared Studio Inc.'),
                'screen_studio': CatalogueEntity(kind='organization', name='Film & Series Studio'),
                'game_studio': CatalogueEntity(kind='organization', name='Arcade Studio'),
            }
            works = {
                'popular': CatalogueEntity(kind='movie', name='Popular Film', attributes={'vote_count': 1000, 'vote_average': 6}),
                'rated': CatalogueEntity(kind='movie', name='Acclaimed Film', attributes={'vote_count': 100, 'vote_average': 9}),
                'unranked': CatalogueEntity(kind='series', name='Unranked Series'),
                'game': CatalogueEntity(kind='game', name='Game', attributes={'game_class': 'game'}),
                'adult': CatalogueEntity(kind='movie', name='Restricted Film', attributes={'adult': True, 'vote_count': 2000}),
            }
            db.add_all([*people.values(), *works.values()])
            await db.flush()
            alias = CatalogueEntity(kind='person', name='Alias', canonical_person_id=people['actor'].id)
            studio_alias = CatalogueEntity(kind='organization', name='Shared Alias',
                canonical_company_id=people['studio'].id)
            db.add_all([alias, studio_alias])
            await db.flush()
            credits = [
                (people['actor'], 'popular', 'actor', None, 199),
                (alias, 'popular', 'director', None, 50),
                (people['actor'], 'rated', 'soundtrack', 'Soundtrack', 50),
                (people['crew'], 'rated', 'director', None, 75),
                (people['partial'], 'rated', 'actor', None, 35),
                (people['composer'], 'rated', 'contributor', 'Original Music Composer', 15),
                (people['sound'], 'rated', 'contributor', 'Sound Designer', 25),
                (people['unranked'], 'unranked', 'actor', None, None),
                (people['game'], 'game', 'writer', None, None),
                (people['adult'], 'adult', 'actor', None, 500),
                (people['studio'], 'popular', 'producer', None, None),
                (studio_alias, 'popular', 'producer', None, None),
                (people['studio'], 'game', 'developer', None, None),
                (people['screen_studio'], 'rated', 'producer', None, None),
                (people['screen_studio'], 'unranked', 'producer', None, None),
                (people['game_studio'], 'game', 'publisher', None, None),
            ]
            db.add_all([CatalogueCredit(work_id=works[work].id, contributor_id=person.id, role=role, role_label=label,
                provider='tmdb' if popularity is not None else 'fixture', source_key=str(index),
                attributes={'popularity': popularity} if popularity is not None else {})
                for index, (person, work, role, label, popularity) in enumerate(credits)])
            await db.commit()

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def browse(self, kind='staff', **params):
        return await self.client.get(f'/tracking/browse/contributors/{kind}', params=params)

    @staticmethod
    def names(response):
        return [item['name'] for item in response.json()['results']]

    async def test_shared_people_ranking_and_birthday_coverage(self):
        self.assertEqual(self.names(await self.browse()),
            ['Screen Director', 'Screen Actor', 'Partial Date', 'Sound Designer', 'Composer'])
        self.assertEqual((await self.browse(sort='score')).status_code, 422)
        self.assertEqual(self.names(await self.browse(sort='birthdays', day='11-27')),
            ['Screen Director', 'Screen Actor', 'Unranked Actor'])
        self.assertEqual(self.names(await self.browse(sort='birthdays', day='11-28')), [])
        self.assertEqual(self.names(await self.browse(job='music')), ['Composer'])
        self.assertEqual(self.names(await self.browse(job='directing')), ['Screen Director', 'Screen Actor'])
        self.assertEqual(self.names(await self.browse(job='acting', sort='birthdays', day='11-27')),
            ['Screen Actor', 'Unranked Actor'])

    async def test_games_scope_and_canonical_studio_across_domains(self):
        self.viewer = None
        self.assertEqual((await self.browse(scope='game')).status_code, 401)
        self.assertNotIn('Game Developer', self.names(await self.browse(sort='birthdays', day='11-27')))
        self.viewer = SimpleNamespace(id=self.user_id, games_access=True)
        game = await self.browse(scope='game', sort='birthdays', day='11-27', job='writing')
        self.assertEqual(self.names(game), ['Game Developer'])
        self.assertEqual(game.json()['results'][0]['domain'], 'game')
        self.assertEqual(game.headers['cache-control'], 'private, no-store')
        self.assertEqual(self.names(await self.browse('studio')),
            ['Film & Series Studio', 'Shared Studio', 'Arcade Studio', 'Fixture Studio'])
        alphabetical = await self.browse('studio', sort='name')
        self.assertEqual(self.names(alphabetical),
            ['Arcade Studio', 'Film & Series Studio', 'Fixture Studio', 'Shared Studio'])
        self.assertEqual(alphabetical.json()['results'][0]['domain'], 'game')
        self.assertEqual(self.names(await self.browse('studio', scope='game')), ['Arcade Studio', 'Shared Studio'])
        self.assertEqual(self.names(await self.browse('studio', scope='series')), ['Film & Series Studio'])
        self.assertEqual((await self.browse('studio', sort='score')).status_code, 422)
        self.viewer = None
        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=False))
            await db.commit()
        self.assertEqual((await self.browse()).status_code, 401)

    async def test_local_indexed_directory_serves_staff_birthdays_jobs_and_studios(self):
        from core.config import settings as app_settings
        from migrations.versions import (
            mt141_contributor_discovery,
            mt142_contributor_ranks,
            mt143_contributor_names,
            mt144_quick_title_prefixes,
            mt145_contributor_tabs,
            mt152_contributor_browse_indexes,
        )

        def migrate(conn):
            conn.execute(text(f'SET LOCAL search_path TO "{self.schema}",public'))
            with Operations.context(MigrationContext.configure(conn)):
                mt141_contributor_discovery.upgrade()
                mt142_contributor_ranks.upgrade()
                mt143_contributor_names.upgrade()
                mt144_quick_title_prefixes.upgrade()
                mt145_contributor_tabs.upgrade()
                mt152_contributor_browse_indexes.upgrade()
                mt152_contributor_browse_indexes.downgrade()
                mt152_contributor_browse_indexes.upgrade()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)

        self.viewer = SimpleNamespace(id=self.user_id, games_access=True)
        async with self.Session() as db:
            p1 = CatalogueEntity(kind='person', name='Local Star', attributes={'birthday': '1985-04-12', 'known_for_department': 'Acting'})
            p2 = CatalogueEntity(kind='person', name='Local Composer', attributes={'birthday': '1985-04-12', 'known_for_department': 'Sound'})
            p3 = CatalogueEntity(kind='person', name='Local Game Dev', attributes={'birthday': '1985-04-12'})
            s1 = CatalogueEntity(kind='organization', name='Local Mega Studio')
            s2 = CatalogueEntity(kind='organization', name='Local Game Studio')
            db.add_all([p1, p2, p3, s1, s2])
            await db.flush()
            alias_person = CatalogueEntity(kind='person', name='Merged Alias Star', canonical_person_id=p1.id)
            alias_studio = CatalogueEntity(kind='organization', name='Merged Alias Studio', canonical_company_id=s1.id)
            db.add_all([alias_person, alias_studio])
            await db.flush()
            await db.execute(text("DELETE FROM contributor_rank"))
            await db.execute(text("DELETE FROM contributor_tab_index"))
            await db.execute(text("DELETE FROM catalogue_contributor_search"))
            await db.execute(text("""
                INSERT INTO catalogue_contributor_search
                    (entity_id, kind, name, search_text, work_count, actor_count, staff_count, screen_count, roles,
                     game_work_count, game_actor_count, game_staff_count, game_roles)
                VALUES
                    (:p1, 'person', 'Local Star', 'local star', 12, 12, 0, 12, '[["actor","Actor"]]'::jsonb, 0, 0, 0, '[]'::jsonb),
                    (:ap, 'person', 'Merged Alias Star', 'merged alias star', 15, 15, 0, 15, '[["actor","Actor"]]'::jsonb, 18, 0, 18, '[["writer","Writer"]]'::jsonb),
                    (:p2, 'person', 'Local Composer', 'local composer', 8, 0, 8, 8, '[["contributor","Original Music Composer"]]'::jsonb, 0, 0, 0, '[]'::jsonb),
                    (:p3, 'person', 'Local Game Dev', 'local game dev', 0, 0, 0, 0, '[]'::jsonb, 15, 0, 15, '[["writer","Writer"]]'::jsonb),
                    (:s1, 'organization', 'Local Mega Studio', 'local mega studio', 40, 0, 0, 40, '[]'::jsonb, 0, 0, 0, '[]'::jsonb),
                    (:as1, 'organization', 'Merged Alias Studio', 'merged alias studio', 50, 0, 0, 50, '[]'::jsonb, 0, 0, 0, '[]'::jsonb),
                    (:s2, 'organization', 'Local Game Studio', 'local game studio', 0, 0, 0, 0, '[]'::jsonb, 20, 0, 0, '[]'::jsonb)
                ON CONFLICT (entity_id) DO UPDATE SET
                    kind = EXCLUDED.kind,
                    name = EXCLUDED.name,
                    search_text = EXCLUDED.search_text,
                    work_count = EXCLUDED.work_count,
                    actor_count = EXCLUDED.actor_count,
                    staff_count = EXCLUDED.staff_count,
                    screen_count = EXCLUDED.screen_count,
                    roles = EXCLUDED.roles,
                    game_work_count = EXCLUDED.game_work_count,
                    game_actor_count = EXCLUDED.game_actor_count,
                    game_staff_count = EXCLUDED.game_staff_count,
                    game_roles = EXCLUDED.game_roles
            """), {'p1': p1.id, 'ap': alias_person.id, 'p2': p2.id, 'p3': p3.id, 's1': s1.id, 'as1': alias_studio.id, 's2': s2.id})
            await db.execute(text("""
                INSERT INTO contributor_rank (entity_id, facts)
                VALUES
                    (:p1, '{"actor": [12, "2024-01-01", 80, 1000, 95.5], "actor+anime": [12, "2024-01-01", 80, 1000, 95.5]}'::jsonb),
                    (:ap, '{"actor": [15, "2024-01-01", 90, 1500, 120.0], "actor+anime": [15, "2024-01-01", 90, 1500, 120.0]}'::jsonb),
                    (:p2, '{"staff": [8, "2024-01-01", 60, 500, 42.0], "staff+anime": [8, "2024-01-01", 60, 500, 42.0]}'::jsonb)
                ON CONFLICT (entity_id) DO UPDATE SET facts = EXCLUDED.facts
            """), {'p1': p1.id, 'ap': alias_person.id, 'p2': p2.id})
            await db.execute(text("""
                INSERT INTO contributor_tab_index (entity_id, movie, series, staff_movie, staff_series)
                VALUES (:s1, true, false, false, false)
                ON CONFLICT (entity_id) DO UPDATE SET movie = true, series = false
            """), {'s1': s1.id})
            await db.commit()

        with patch.object(app_settings, 'local_contributor_search_enabled', True):
            self.assertEqual(self.names(await self.browse()), ['Local Star', 'Local Composer'])
            self.assertEqual(self.names(await self.browse(job='music')), ['Local Composer'])
            self.assertEqual(self.names(await self.browse(scope='game')), ['Local Game Dev'])
            self.assertEqual(self.names(await self.browse(sort='birthdays', day='04-12')),
                ['Local Star', 'Local Composer', 'Local Game Dev'])
            self.assertEqual(self.names(await self.browse('studio')), ['Local Mega Studio', 'Local Game Studio'])
            self.assertEqual(self.names(await self.browse('studio', sort='name')), ['Local Game Studio', 'Local Mega Studio'])
            self.assertEqual(self.names(await self.browse('studio', scope='game')), ['Local Game Studio'])
            self.assertEqual(self.names(await self.browse('studio', scope='movie')), ['Local Mega Studio'])
            self.assertEqual(self.names(await self.browse('studio', scope='series')), [])

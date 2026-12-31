"""Verify inline profile comparison endpoints mirror the viewed user's statuses."""

import importlib
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from core.game_access import approved_games_viewer
from dependencies import get_current_user
from models import Media, MediaType, TrackedEntry, User, UserProfileData
from models.base import PrivacyLevel
from models.catalogue import CatalogueEntity
from models.games import GameEntry
from routers.games import router as games_router
import test_statistics_pg as fixture


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class ProfileCompareTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for revision in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation',
                                 'mt116_movie_list_read_model', 'mt117_profile_list_inputs',
                                 'mt118_profile_placement_sources', 'mt148_read_model_push_all',
                                 'mt134_movie_list_facts', 'mt135_game_list_facts'):
                    importlib.import_module(f'migrations.versions.{revision}').upgrade()
                importlib.import_module('migrations.versions.mt118_profile_placement_sources').activate_capture()

        await fixture.StatisticsDatabaseTests.asyncSetUp(
            self, template_key='stats_profile_compare', post_migrate=migrate
        )
        self.app.include_router(games_router)

        async with self.Session.begin() as db:
            target = User(username='alice', email='alice@example.test', password_hash='x', api_key='alice-compare-key')
            db.add(target)
            await db.flush()
            db.add(UserProfileData(user_id=target.id, privacy_level=PrivacyLevel.public, profile_color='#e85d7d'))
            self.target_id = target.id

        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
        self.app.dependency_overrides[approved_games_viewer] = lambda: self.viewer

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def test_screen_compare_mirrors_target_status_even_when_viewer_status_differs(self):
        async with self.Session.begin() as db:
            m1 = Media(title='Breaking Bad', media_type=MediaType.series, tmdb_data={'genres': ['Drama']})
            m2 = Media(title='Severance', media_type=MediaType.series, tmdb_data={'genres': ['Sci-Fi']})
            m3 = Media(title='Viewer Only', media_type=MediaType.series, tmdb_data={'genres': ['Drama']})
            db.add_all([m1, m2, m3])
            await db.flush()
            db.add_all([
                # Alice has m1 in completed (score 10), m2 in watching (score 7)
                TrackedEntry(user_id=self.target_id, media_id=m1.id, status='completed', manual_score=10),
                TrackedEntry(user_id=self.target_id, media_id=m2.id, status='watching', manual_score=7),
                # Viewer has m1 in watching (different status!, score 8), no score on m2, plus viewer-only m3
                TrackedEntry(user_id=self.user_id, media_id=m1.id, status='watching', manual_score=8),
                TrackedEntry(user_id=self.user_id, media_id=m2.id, status='completed', manual_score=None),
                TrackedEntry(user_id=self.user_id, media_id=m3.id, status='completed', manual_score=9),
            ])
            m1_id, m2_id, m3_id = m1.id, m2.id, m3.id

        shared = (await self.client.get('/tracking/profile/alice/series/compare', params={'status': 'completed'})).json()
        self.assertEqual([row['id'] for row in shared['results']], [m1_id])
        self.assertEqual(shared['results'][0]['status'], 'completed')
        self.assertEqual(shared['results'][0]['score'], 10.0)
        self.assertEqual(shared['results'][0]['compare_score'], 8.0)
        self.assertEqual(shared['status_counts'], {'completed': 1})
        self.assertEqual(shared['group_counts'], {'completed': 1})

        full = (await self.client.get('/tracking/profile/alice/series/compare', params={'show_all': 'true'})).json()
        self.assertEqual({row['id'] for row in full['results']}, {m1_id, m2_id, m3_id})
        self.assertEqual(full['total'], 3)
        only = next(row for row in full['results'] if row['id'] == m3_id)
        self.assertIsNone(only['score'])
        self.assertEqual(only['compare_score'], 9)
        self.assertEqual(full['status_counts'], {'completed': 2, 'watching': 1})

    async def test_games_compare_mirrors_target_status_and_reports_counts(self):
        async with self.Session.begin() as db:
            g1 = CatalogueEntity(name='Elden Ring', kind='game', attributes={'release_date': '2022-02-25', 'genres': ['RPG']})
            g2 = CatalogueEntity(name='Hollow Knight', kind='game', attributes={'release_date': '2017-02-24', 'genres': ['Action']})
            g3 = CatalogueEntity(name='Viewer Only Game', kind='game', attributes={'release_date': '2023-01-01', 'genres': ['RPG']})
            db.add_all([g1, g2, g3])
            await db.flush()
            db.add_all([
                GameEntry(user_id=self.target_id, work_id=g1.id, status='completed', score=10),
                GameEntry(user_id=self.target_id, work_id=g2.id, status='playing', score=8),
                # Viewer has g1 in playing (different status!), g2 unrated, and viewer-only g3
                GameEntry(user_id=self.user_id, work_id=g1.id, status='playing', score=9),
                GameEntry(user_id=self.user_id, work_id=g2.id, status='completed', score=None),
                GameEntry(user_id=self.user_id, work_id=g3.id, status='completed', score=10),
            ])
            await db.execute(text("""
                INSERT INTO game_list_facts (id, title, year, genres)
                VALUES (:g1, 'elden ring', '2022', ARRAY['RPG']),
                       (:g2, 'hollow knight', '2017', ARRAY['Action']),
                       (:g3, 'viewer only game', '2023', ARRAY['RPG'])
                ON CONFLICT (id) DO NOTHING
            """), {'g1': g1.id, 'g2': g2.id, 'g3': g3.id})
            g1_id, g2_id, g3_id = g1.id, g2.id, g3.id

        shared = (await self.client.get('/tracking/games/users/alice/compare', params={'status': 'completed'})).json()
        self.assertEqual([row['id'] for row in shared['results']], [g1_id])
        self.assertEqual(shared['results'][0]['status'], 'completed')
        self.assertEqual(shared['results'][0]['score'], 10.0)
        self.assertEqual(shared['results'][0]['compare_score'], 9.0)
        self.assertEqual(shared['status_counts'], {'completed': 1})
        self.assertEqual(shared['group_counts'], {'completed': 1})

        full = (await self.client.get('/tracking/games/users/alice/compare', params={'show_all': 'true'})).json()
        self.assertEqual({row['id'] for row in full['results']}, {g1_id, g2_id, g3_id})
        self.assertEqual(full['total'], 3)
        only = next(row for row in full['results'] if row['id'] == g3_id)
        self.assertIsNone(only['score'])
        self.assertEqual(only['compare_score'], 10)
        self.assertEqual(full['status_counts'], {'completed': 2, 'playing': 1})


if __name__ == '__main__':
    unittest.main()

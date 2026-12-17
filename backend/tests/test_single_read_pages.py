"""Unit tests for push-invalidated read models and single-read page access paths."""

from datetime import datetime, timezone
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault('SECRET_KEY', 'single-read-test-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import contains_eager

from core import activity_feed, contributor_career, game_metadata, game_read_model, profile_overview, read_models
from core.activity_ratings import AIRED, series_rating_breakdown
from models import GlobalSettings, TrackingPreferences, User, UserSettings
from routers import tracking


def _compile_pg(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def _viewer_base_query():
    return (
        select(User, UserSettings, TrackingPreferences, GlobalSettings)
        .outerjoin(User.profile)
        .options(contains_eager(User.profile))
        .outerjoin(UserSettings, UserSettings.user_id == User.id)
        .outerjoin(TrackingPreferences, TrackingPreferences.user_id == User.id)
        .outerjoin(GlobalSettings, GlobalSettings.id == 1)
        .where(User.id == 7, User.session_version == 1)
    )


class PushInvalidationReadModelTests(unittest.IsolatedAsyncioTestCase):
    def test_read_queries_use_document_flags_without_source_revision_join(self):
        key = read_models.DocumentKey('movie_detail', '10525', 'original', 3)
        sqls = [
            _compile_pg(read_models._READ),
            _compile_pg(read_models._READ_WITH_DEPENDENCIES),
            _compile_pg(read_models._READ_VARIANTS),
            _compile_pg(read_models.current_document(key)),
            _compile_pg(read_models.current_profile_document('profile_overview', 'summary', 1)),
            _compile_pg(read_models.current_variants_lateral('game_detail', 'CAST(catalogue_entities.id AS text)', 2, ('original',))),
        ]
        for sql in sqls:
            self.assertIn('read_model_documents', sql)
            self.assertNotIn('read_model_source_revisions', sql)
            self.assertNotIn('jsonb_to_recordset', sql)
            self.assertIn('document.deleted', sql)

    async def test_publish_syncs_dependencies_only_when_document_row_changed(self):
        key = read_models.DocumentKey('movie_detail', '42', 'original', 3)
        expected = {read_models.Source('media', 42): read_models.SourceRevision(1)}

        changed_db = MagicMock()
        changed_result = MagicMock()
        changed_result.scalar_one_or_none.return_value = 1
        changed_db.execute = AsyncMock(side_effect=[changed_result, MagicMock()])
        with patch.object(read_models, 'lock_sources', AsyncMock(return_value=True)):
            self.assertTrue(await read_models.publish(changed_db, key, expected, {'title': 'Changed'}))
        self.assertEqual(changed_db.execute.await_count, 2)
        self.assertIs(changed_db.execute.await_args_list[0].args[0], read_models._PUBLISH)
        self.assertIs(changed_db.execute.await_args_list[1].args[0], read_models._SYNC_DEPENDENCIES)

        unchanged_db = MagicMock()
        unchanged_result = MagicMock()
        unchanged_result.scalar_one_or_none.return_value = None
        unchanged_db.execute = AsyncMock(return_value=unchanged_result)
        with patch.object(read_models, 'lock_sources', AsyncMock(return_value=True)):
            self.assertTrue(await read_models.publish(unchanged_db, key, expected, {'title': 'Same'}))
        self.assertEqual(unchanged_db.execute.await_count, 1)
        self.assertIs(unchanged_db.execute.await_args_list[0].args[0], read_models._PUBLISH)


class SingleReadCompilationTests(unittest.TestCase):
    def test_title_page_context_query_compiles_without_source_revision_join(self):
        with (
            patch('core.movie_read_model.enabled', return_value=True),
            patch('core.series_read_model.enabled', return_value=True),
            patch('core.series_release_index.enabled', return_value=True),
            patch('core.related_read_model.enabled', return_value=True),
        ):
            query, names = tracking.attach_title_read(_viewer_base_query(), 10525, 7, episodes=False)
        sql = _compile_pg(query)
        self.assertIn('title_friends', names)
        self.assertIn('title_docs', names)
        self.assertIn('read_model_documents', sql)
        self.assertNotIn('read_model_source_revisions', sql)
        self.assertEqual(sql.count('FROM read_model_documents'), 1)
        self.assertIsNone(tracking.unpack_attached_title([None] * len(names), names))

    def test_profile_overview_page_context_query_compiles_with_inline_series_ratings(self):
        with (
            patch('core.profile_overview_summary.enabled', return_value=True),
            patch('core.profile_favorites.enabled', return_value=True),
            patch('core.activity_cards.enabled', return_value=True),
        ):
            query, names = profile_overview.attach_overview_read(_viewer_base_query(), 'testing', 7)
        sql = _compile_pg(query)
        self.assertIn('overview_user', sql)
        self.assertIn('overview_profile', sql)
        self.assertIn('series_ratings', sql)
        self.assertIn('has_tracked_entry', sql)
        self.assertEqual(sql.count('FROM read_model_documents'), 1)
        self.assertNotIn('read_model_source_revisions', sql)
        self.assertIn('overview_docs', names)
        self.assertIn('shared_activity', names)
        self.assertIsNone(profile_overview.unpack_attached_overview([None] * len(names), names))

    def test_game_detail_page_context_query_compiles_reusing_viewer_profile(self):
        query, names = game_read_model.attach_overview_read(
            _viewer_base_query(), 81674, 7, 'US', include_related=True,
        )
        sql = _compile_pg(query)
        self.assertIn('overview_quote', sql)
        self.assertIn('overview_related', names)
        self.assertIn('overview_show_anime', names)
        self.assertNotIn('read_model_source_revisions', sql)
        # The outer viewer query joins user_profiles once (the second occurrence is inside the friends subquery).
        self.assertNotIn('LEFT OUTER JOIN user_profiles ON', sql.split('LEFT OUTER JOIN game_child_states', 1)[1].split('AS anon_', 1)[0])

    def test_contributor_game_tab_evidence_evaluates_retry_once(self):
        expr = contributor_career.game_tab_evidence('person', 123, datetime(2026, 1, 1))
        sql = _compile_pg(select(expr))
        self.assertEqual(sql.count('next_attempt_at >'), 1)
        self.assertIn('FROM catalogue_identities JOIN catalogue_metadata_snapshots', sql)


class InlineActivityRatingsAndLocalGameStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_present_profile_computes_series_rating_breakdown_without_db_queries(self):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=AssertionError('Unexpected SQL query during present_profile'))
        rows = [
            {
                'card_id': 'c1',
                'sort_at': '2026-06-01T12:00:00',
                'author_id': 7,
                'kind': 'series',
                'subject_id': 100,
                'status': 'watching',
                'score': 8.5,
                'payload': {'rating_changed': True, 'episode_order': AIRED},
                'username': 'alice',
                'display_name': 'Alice',
                'has_avatar': False,
                'title': 'Show A',
                'poster_path': '/a.jpg',
                'screen_images': None,
                'seasons': [],
                'name': None,
                'image_url': None,
                'game_class': None,
                'completion_seconds': None,
                'preferences': None,
                'has_tracked_entry': True,
                'tracked_rating_mode': 'manual',
                'tracked_manual_score': 8.5,
                'tracked_season_scores': {'1': 8.0, '2': 9.0},
                'series_ratings': [{'order': AIRED, 'season': 2, 'rating': 9.5}],
            },
            {
                'card_id': 'c2',
                'sort_at': '2026-06-01T11:00:00',
                'author_id': 7,
                'kind': 'series',
                'subject_id': 101,
                'status': 'completed',
                'score': 7.0,
                'payload': {'rating_snapshot': True, 'episode_order': 'tvdb:dvd'},
                'username': 'alice',
                'display_name': 'Alice',
                'has_avatar': False,
                'title': 'Show B',
                'poster_path': '/b.jpg',
                'screen_images': None,
                'seasons': [],
                'name': None,
                'image_url': None,
                'game_class': None,
                'completion_seconds': None,
                'preferences': None,
                'has_tracked_entry': False,
                'tracked_rating_mode': None,
                'tracked_manual_score': None,
                'tracked_season_scores': None,
                'series_ratings': [
                    {'order': AIRED, 'season': None, 'rating': 7.0},
                    {'order': 'tvdb:dvd', 'season': 1, 'rating': 7.5},
                ],
            },
        ]
        cards = await activity_feed.present_profile(db, rows)
        self.assertEqual(cards[0]['rating_breakdown'], {
            'series_score': 8.5,
            'season_scores': {'1': 8.0, '2': 9.5},
        })
        self.assertEqual(cards[1]['rating_breakdown'], {
            'series_score': 7.0,
            'season_scores': {'1': 7.5},
        })
        self.assertEqual(
            series_rating_breakdown(
                AIRED,
                entry=SimpleNamespace(rating_mode='seasons', manual_score=None, season_scores={'1': 8.0, '2': 9.0}),
                season_rows=[(AIRED, 2, 10.0)],
            ),
            {'series_score': 8.5, 'season_scores': {'1': 8.0, '2': 10.0}},
        )

    async def test_local_igdb_prepared_status_and_ensure_avoid_commit(self):
        work = SimpleNamespace(
            id=81674,
            kind='game',
            attributes={'igdb_id': 1942, 'game_class': 'game'},
            game_refresh_observations={},
            updated_at=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        identities = [SimpleNamespace(namespace='igdb.game', external_id='1942')]
        with patch('core.local_authority.is_local', return_value=True):
            status = game_metadata.prepared_status(work, '1942', datetime(2026, 6, 1, 12, 0))
            self.assertIsNotNone(status)
            self.assertTrue(status['primary_ready'])
            self.assertEqual(status['state'], 'ready')
            db = MagicMock()
            db.commit = AsyncMock(side_effect=AssertionError('Local IGDB ensure should not commit'))
            service = game_metadata.GameMetadata(MagicMock())
            ensured, changed = await service.ensure(db, work, identities=identities, wait_seconds=0.1)
            self.assertFalse(changed)
            self.assertTrue(ensured['primary_ready'])


if __name__ == '__main__':
    unittest.main()

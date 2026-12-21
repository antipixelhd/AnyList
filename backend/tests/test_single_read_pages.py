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

from core import (
    activity_feed,
    contributor_career,
    contributor_screen_window,
    game_imdb_enrichment,
    game_metadata,
    game_read_model,
    indexed_profile_placements,
    profile_overview,
    read_models,
)
from core.activity_ratings import AIRED, series_rating_breakdown
from models import GlobalSettings, Media, MediaType, TrackingPreferences, User, UserSettings
from models.media import _sync_media_is_anime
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

    def test_activity_feed_uses_media_is_anime_without_jsonb_path_exists(self):
        self.assertIn('m.is_anime', activity_feed._SCREEN_ELIGIBLE)
        self.assertNotIn('jsonb_path_exists', activity_feed._SCREEN_ELIGIBLE)
        self.assertNotIn('tmdb_data', activity_feed._SCREEN_ELIGIBLE)

    def test_profile_placements_use_push_invalidation_without_source_revisions_join(self):
        self.assertNotIn('read_model_source_revisions', str(indexed_profile_placements._STALE_TITLES))
        self.assertNotIn('jsonb_to_recordset', str(indexed_profile_placements._STALE_TITLES))
        self.assertIn('stale', str(indexed_profile_placements._STALE_TITLES))
        self.assertNotIn('read_model_source_revisions', indexed_profile_placements._INDEXED_PAGE)
        self.assertNotIn('jsonb_to_recordset', indexed_profile_placements._INDEXED_PAGE)
        self.assertIn('OR stale OR deleted', indexed_profile_placements._INDEXED_PAGE)

    def test_contributor_single_read_uses_push_invalidation_and_stable_sql_across_users(self):
        q1, names1 = contributor_career.attach_contributor_read(
            _viewer_base_query(), 'person', 'catalogue:8523', 7,
            role=None, studio_pages=[], include_tab_snapshot=True, check_screen_pref=True,
        )
        q2, _ = contributor_career.attach_contributor_read(
            _viewer_base_query(), 'person', 'catalogue:9999', 42,
            role=None, studio_pages=[], include_tab_snapshot=True, check_screen_pref=True,
        )
        c1 = q1.compile(dialect=postgresql.dialect())
        c2 = q2.compile(dialect=postgresql.dialect())
        sql1, sql2 = str(c1), str(c2)
        self.assertEqual(sql1, sql2)
        self.assertNotIn('read_model_source_revisions', sql1)
        self.assertNotIn('title_credits', sql1)
        self.assertIn('^[1-9][0-9]{0,9}$', sql1)
        self.assertIn('push_version', c1.params.values())
        self.assertIn('viewer_overlay', c1.params.values())
        self.assertIn('user_tmdb_key', names1)

        import warnings
        from sqlalchemy.exc import SAWarning

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always', SAWarning)
            sq, _ = contributor_career.attach_contributor_read(
                _viewer_base_query(), 'studio', 'catalogue:2712', 7,
                role=None, studio_pages=['movie:1', 'series:1'], include_tab_snapshot=True, check_screen_pref=True,
            )
            ssql = _compile_pg(sq)
        self.assertEqual([w for w in caught if 'cartesian' in str(w.message).lower()], [])
        self.assertNotIn('read_model_source_revisions', ssql)
        self.assertNotIn('title_credits', ssql)
        self.assertIn('career_timeline_pages', ssql)
        self.assertIn('OFFSET 0', ssql)
        self.assertIn('id_sets', ssql)

    def test_game_detail_single_read_includes_job_headers(self):
        query, names = game_read_model.attach_overview_read(
            _viewer_base_query(), 138284, 7, 'US', include_related=True,
        )
        compiled = query.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.assertIn('overview_job_headers', names)
        self.assertIn('overview_has_shared_credit', names)
        self.assertNotIn('FROM catalogue_credits, catalogue_entities', sql)
        param_vals = list(compiled.params.values())
        self.assertIn('game_credit_job', param_vals)
        self.assertTrue(any(isinstance(v, (list, tuple)) and 'game_ratings_job' in v for v in param_vals))


class MediaAnimeAndOverlayTests(unittest.TestCase):
    def test_media_sync_is_anime_matches_projection_rules(self):
        anime_movie = Media(media_type=MediaType.movie, title='Spirited Away',
                            tmdb_data={'genres': [{'name': 'Animation'}], 'original_language': 'ja'})
        _sync_media_is_anime(None, None, anime_movie)
        self.assertTrue(anime_movie.is_anime)

        western_movie = Media(media_type=MediaType.movie, title='Toy Story',
                              tmdb_data={'genres': ['Animation'], 'original_language': 'en', 'origin_country': ['US']})
        _sync_media_is_anime(None, None, western_movie)
        self.assertFalse(western_movie.is_anime)

        episode = Media(media_type=MediaType.episode, title='Ep 1',
                        tmdb_data={'genres': ['Animation'], 'original_language': 'ja'})
        _sync_media_is_anime(None, None, episode)
        self.assertFalse(episode.is_anime)

    def test_contributor_window_and_timeline_overlays_match_editor_contract(self):
        overlay = {
            'available': True,
            'rows': [
                {
                    'id': 10,
                    'media_type': 'movie',
                    'tmdb_id': 550,
                    'imdb_id': 'tt0137523',
                    'release_date': '1999-10-15',
                    'poster_path': '/poster.jpg',
                    'backdrop_path': '/bg.jpg',
                    'tmdb_data': {},
                    'favorite': True,
                    'desired': True,
                    'entry': {
                        'status': 'completed',
                        'progress': 1,
                        'manual_score': 9.0,
                        'rating_mode': 'manual',
                        'season_scores': None,
                        'favorite': False,
                        'start_date': '2026-01-02',
                        'finish_date': '2026-01-03',
                        'rewatch_count': 1,
                        'notes': 'Great',
                    },
                }
            ],
        }
        works = [
            {'key': 'movie:550', 'id': None, 'tmdb_id': 550, 'type': 'movie', 'title': 'Fight Club'},
            {'key': 'series:999', 'id': None, 'tmdb_id': 999, 'type': 'series', 'title': 'Other Show'},
        ]
        selected, list_count, total, has_more, has_series = contributor_screen_window.apply_window_overlay(
            overlay, works, media_type='all', list_scope='all', status='', page=1, page_size=40,
        )
        self.assertEqual(list_count, 1)
        self.assertEqual(total, 2)
        self.assertFalse(has_more)
        self.assertTrue(has_series)
        self.assertEqual(selected[0]['id'], 10)
        self.assertEqual(selected[0]['list_status'], 'completed')
        self.assertEqual(selected[0]['score'], 9.0)
        self.assertTrue(selected[0]['favorite'])
        self.assertEqual(selected[0]['editor_library'], {'available': True, 'desired': True})
        self.assertIsNone(selected[1]['entry'])

        timeline_count = contributor_screen_window.apply_timeline_overlay(overlay, works, works)
        self.assertEqual(timeline_count, 1)

    def test_game_defer_or_status_computes_status_and_queues_off_path_admission(self):
        pending = []
        unmapped = game_imdb_enrichment.defer_or_status(
            None, kind='game_credit_job', provider='imdb', work_id=100,
            has_imdb_title=False, has_shared_credit=False, pending_admissions=pending,
        )
        self.assertEqual(unmapped['coverage'], 'unmapped')
        self.assertEqual(pending, [])

        missing_steam = game_imdb_enrichment.defer_or_status(
            None, kind='game_ratings_job', provider='steam', work_id=100,
            pending_admissions=pending,
        )
        self.assertEqual(missing_steam['state'], 'pending')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][:3], ('steam', 'game_ratings_job', 100))

        fresh = game_imdb_enrichment.defer_or_status(
            {
                'coverage': 'complete', 'complete': True, 'received': 10, 'total': 10,
                'requested_at': None, 'access_revision': None, 'usable_principals': False,
                'lease_until': None, 'next_attempt_at': None, 'error_code': None,
                'expires_at': '2099-01-01T00:00:00',
            },
            kind='game_ratings_job', provider='steam', work_id=100, pending_admissions=pending,
        )
        self.assertEqual(fresh['state'], 'ready')
        self.assertTrue(fresh['complete'])
        self.assertEqual(len(pending), 1)  # Did not queue admission for fresh snapshot!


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

    async def test_cached_page_context_statements_are_cacheable_and_preserve_headers(self):
        import json
        import warnings
        from sqlalchemy.exc import SAWarning
        from pydantic import BaseModel
        from routers.auth import _json_model_response, _page_context_cached_statement

        cases = [
            ('bare', (False, False, True, False), None, True),
            ('title', (True, False, True, True), ('title', False, (True, True, True, True)), True),
            ('game_local', (False, False, True, False), ('game', True, True, True), True),
            ('game_remote', (False, False, True, False), ('game', True, True, False), True),
            ('profile', (False, False, True, False), ('profile', (True, True, True)), True),
            ('person', (False, False, True, False), ('contributor', 'person', 'catalogue', None, False, True, True, False), True),
            ('studio_slice', (False, False, True, False), ('contributor', 'studio', 'catalogue', None, True, True, True, True), True),
        ]
        for label, bkey, akey, notif in cases:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always', SAWarning)
                stmt, _ = _page_context_cached_statement(bkey, akey, notif)
                self.assertIsNotNone(stmt._generate_cache_key(), f'{label} must be SQLAlchemy-cacheable')
                sql = _compile_pg(stmt)
            self.assertEqual([w for w in caught if 'cartesian' in str(w.message).lower()], [], f'{label} cartesian warning')
            if label == 'game_local':
                self.assertIn('catalogue_relationships', sql)
            if label == 'studio_slice':
                self.assertIn('studio_page1_slice', sql)

        class _Sample(BaseModel):
            ok: bool
            count: int

        resp = _json_model_response(_Sample(ok=True, count=3))
        self.assertEqual(resp.headers.get('cache-control'), 'private, no-store')
        self.assertEqual(resp.media_type, 'application/json')
        self.assertEqual(json.loads(resp.body), {'ok': True, 'count': 3})

    async def test_person_game_roles_short_circuits_without_scanning_games_when_empty(self):
        from core import game_imdb_snapshot

        db = MagicMock()
        db.scalar = AsyncMock(side_effect=['gen-1', []])
        db.scalars = AsyncMock(side_effect=AssertionError('Should not query verified_bindings when person has no game_ids'))
        roles = await game_imdb_snapshot.person_game_roles(db, 'nm9999999')
        self.assertEqual(roles, set())
        self.assertEqual(db.scalar.await_count, 2)

    async def test_stored_game_modes_compiles_for_both_person_roles(self):
        from core import contributor_availability

        compiled = []

        async def _fake_scalar(stmt):
            sql = _compile_pg(stmt)
            compiled.append(sql)
            return len(compiled) == 1

        db = MagicMock()
        db.scalar = AsyncMock(side_effect=_fake_scalar)
        found = await contributor_availability.stored_game_modes(db, 12345, ('actor', 'staff'))
        self.assertEqual(found, {'actor'})
        self.assertEqual(len(compiled), 2)
        self.assertTrue(all('game_contributor_credits' in sql for sql in compiled))

    async def test_profile_overview_summary_totals_include_all_statuses_and_games(self):
        from core import profile_overview_summary

        def _entry(mid, kind, status, score=None, anime=False):
            return SimpleNamespace(
                id=mid, media_type=kind, tmdb_id=mid, tvdb_id=None, is_anime=anime,
                status=status, rating_mode='manual', manual_score=score, season_scores=None,
                _mapping={'genres': []},
            )

        entries = [
            _entry(1, MediaType.movie, 'completed', score=8.0),
            _entry(2, MediaType.movie, 'dropped', score=4.0),
            _entry(3, MediaType.movie, 'planning'),
            _entry(4, MediaType.movie, 'paused', anime=True),
            _entry(5, MediaType.series, 'watching', score=9.0),
            _entry(6, MediaType.series, 'paused', score=7.0),
            _entry(7, MediaType.series, 'planning'),
        ]
        games = [
            SimpleNamespace(status='completed', score=9.0, total_seconds=7200),
            SimpleNamespace(status='dropped', score=5.0, total_seconds=1800),
            SimpleNamespace(status='paused', score=None, total_seconds=None),
            SimpleNamespace(status='planning', score=None, total_seconds=0),
        ]
        visible = profile_overview_summary.project(entries, [], [], games, show_anime=True)
        self.assertEqual(visible['movie']['current']['total'], 4)
        self.assertEqual(visible['series']['current']['total'], 3)
        self.assertEqual(visible['game']['current']['total'], 4)
        self.assertEqual(visible['game']['viewing']['estimated_watch_minutes'], 150.0)
        self.assertEqual(visible['game']['scores']['average'], 7.0)

        filtered = profile_overview_summary.project(entries, [], [], games, show_anime=False)
        self.assertEqual(filtered['movie']['current']['total'], 3)
        self.assertEqual(filtered['game']['current']['total'], 4)

    async def test_profile_overview_games_only_authenticated_viewer_compiles(self):
        viewer = SimpleNamespace(id=7, is_admin=False, games_access=True)
        db = MagicMock()
        compiled = []

        async def _fake_execute(stmt):
            compiled.append(_compile_pg(stmt))
            result = MagicMock()
            result.one_or_none.return_value = None
            return result

        db.execute = AsyncMock(side_effect=_fake_execute)
        with self.assertRaises(Exception):
            await profile_overview.read(db, MagicMock(), 'alice', viewer, show_screen=False, show_games=True)
        self.assertEqual(len(compiled), 1)
        self.assertIn('read_model_documents', compiled[0])


if __name__ == '__main__':
    unittest.main()

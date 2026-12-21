"""Result policy, provider forwarding, and partial preference validation."""
import os
import asyncio
import time
import unittest
from datetime import date
from unittest.mock import AsyncMock, patch, MagicMock
from types import SimpleNamespace

os.environ.setdefault('SECRET_KEY', 'results-filter-tests')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from core.catalog_search import (matches_result_filters, search_rank, has_streaming_offer,
                                  enrich_search_evidence, enrich_search_categories,
                                  media_search_rank, title_ends_with_world_premiere)
from core.cinema_releases import theatrical_dates
from core.browse import remote_params, remote_page
from core import tmdb
from schemas import UserProfileUpdate, UserProfileResponse
from core.catalog_search import result_filters
from core.result_categories import AWARDS_SHOW, default_excluded_categories
from pydantic import ValidationError


class ResultPolicyTests(unittest.TestCase):
    def test_world_premiere_suffix_is_case_insensitive_and_allows_trailing_punctuation(self):
        for value in ('Pilot World Premiere', 'Pilot world premiere  ', 'Pilot WORLD PREMIERE!!!'):
            self.assertTrue(title_ends_with_world_premiere({'title': value}))
            self.assertFalse(matches_result_filters({'title': value}, 'movie', excluded_genres=[]))
        for value in ('World Premiere Redux', 'World Premieres', 'World Premiere 2026'):
            self.assertFalse(title_ends_with_world_premiere({'name': value}))
            self.assertTrue(matches_result_filters({'name': value}, 'series', excluded_genres=[]))

    def test_remote_tv_type_is_category_evidence(self):
        self.assertFalse(matches_result_filters({'name': 'The Hour', 'type': 'Talk Show'},
                                                'series', excluded_genres=[10767]))
        self.assertTrue(matches_result_filters({'name': 'The Hour', 'type': 'Talk Show'},
                                               'series', excluded_genres=[]))
        self.assertTrue(matches_result_filters({'name': 'The Hour', 'type': 'Scripted'},
                                               'series', excluded_genres=[10767]))

    def test_category_defaults_enable_all_without_overriding_explicit_empty_selection(self):
        expected = [AWARDS_SHOW, 99, 10402, 10763, 10764, 10766, 10767, 10770]
        self.assertEqual(UserProfileResponse().excluded_categories, expected)
        self.assertEqual(UserProfileUpdate().excluded_categories, expected)
        self.assertEqual(UserProfileUpdate(excluded_categories=expected).model_dump(exclude_unset=True),
                         {'excluded_categories': expected})
        self.assertEqual(UserProfileUpdate().model_dump(exclude_unset=True), {})
        self.assertEqual(UserProfileUpdate(excluded_categories=[]).model_dump(exclude_unset=True), {'excluded_categories': []})
        first = default_excluded_categories()
        first.clear()
        self.assertEqual(default_excluded_categories(), expected)

    def test_awards_show_uses_named_category_without_excluding_history(self):
        for genre in ('Awards Show', {'id': 36, 'name': 'Awards Show'}, {'id': 36, 'slug': 'awards-show'}):
            item = {'genres': [genre]}
            self.assertFalse(matches_result_filters(item, 'series', excluded_genres=[AWARDS_SHOW]))
            self.assertTrue(matches_result_filters(item, 'series', excluded_genres=[]))
        self.assertTrue(matches_result_filters({'genre_ids': [36]}, 'movie', excluded_genres=[AWARDS_SHOW]))

    def test_combined_search_does_not_give_movies_two_availability_bonuses(self):
        # Representative metadata, deliberately giving the movie both signals.
        offers = {'DE': {'flatrate': [{'provider_id': 1}]}}
        movie = {'title': 'Silo', 'vote_count': 150, 'popularity': 3,
                 'poster_path': '/movie.jpg', 'watch_providers': offers,
                 'theatrical_release_dates_by_country': {'DE': ['2021-01-01']}}
        series = {'name': 'Silo', 'vote_count': 1500, 'popularity': 30,
                  'poster_path': '/series.jpg', 'watch_providers': offers}
        movie_score = media_search_rank('silo', movie, 'movie')
        series_score = media_search_rank('silo', series, 'series')
        self.assertGreater(series_score, movie_score)
        self.assertEqual(movie_score, media_search_rank('silo',
            {**movie, 'theatrical_release_dates_by_country': {}}, 'movie'))
        # Equal popularity and votes should yield equal scores across types.
        self.assertEqual(movie_score, media_search_rank('silo',
            {**series, 'vote_count': 150, 'popularity': 3}, 'series'))

    def test_shared_rank_balances_exact_match_with_popularity_and_availability(self):
        exact_low = {'title':'War', 'vote_count':10, 'popularity':8, 'poster_path':'/war.jpg'}
        exact_high = {'name':'War', 'vote_count':1000, 'popularity':80, 'poster_path':'/war.jpg'}
        prefix = {'title':'War Stories', 'vote_count':100000, 'popularity':30}
        self.assertGreater(search_rank('war', exact_high), search_rank('war', exact_low))
        self.assertGreater(search_rank('war', prefix, streaming_available=True), search_rank('war', exact_low))
        self.assertGreater(search_rank('war', exact_high, streaming_available=True), search_rank('war', prefix, streaming_available=True))
        self.assertGreater(search_rank('war', exact_low, streaming_available=True), search_rank('war', exact_low))
        self.assertEqual(search_rank('war', exact_low), search_rank('war', {**exact_low, 'poster_path':None}))
        self.assertTrue(has_streaming_offer({'watch_providers':{'DE':{'flatrate':[{'provider_id':1}]}}}, 'DE'))
        self.assertFalse(has_streaming_offer({'watch_providers':{'DE':{'rent':[{'provider_id':1}]}}}, 'DE'))

    def test_planned_theatrical_release_is_evidence_before_opening(self):
        future = {'title':'War', 'vote_count':10, 'release_dates':{'results':[
            {'iso_3166_1':'DE','release_dates':[{'type':3,'release_date':'2099-10-01T00:00:00.000Z'}]}
        ]}}
        self.assertEqual(theatrical_dates(future, 'DE'), ['2099-10-01'])
        self.assertGreater(search_rank('war', future, theatrical=True),
                           search_rank('war', future, theatrical=False))
        self.assertGreater(media_search_rank('war', future, 'movie'),
                           media_search_rank('war', {**future, 'release_dates': {}}, 'movie'))

    def test_runtime_boundary_unknown_and_series(self):
        for runtime, expected in ((2, False), (29, False), (30, True), (31, True), (None, True), (0, True)):
            self.assertEqual(matches_result_filters({'runtime': runtime}, 'movie', min_runtime=30), expected)
        self.assertTrue(matches_result_filters({'runtime': 2}, 'movie', min_runtime=0))
        self.assertTrue(matches_result_filters({'runtime': 2}, 'series', min_runtime=30))

    def test_any_excluded_category_matches_ids_objects_or_names(self):
        for item in ({'genre_ids':[18,99]}, {'genres':[{'id':10764,'name':'Localized label'}]},
                     {'genres':['Documentary']}, {'genres':[{'name':'Documentary'}]}):
            self.assertFalse(matches_result_filters(item, 'movie', excluded_genres=[99,10764]))
        self.assertTrue(matches_result_filters({'genre_ids':[18]}, 'movie', excluded_genres=[99,10764]))
        self.assertTrue(matches_result_filters({'genre_ids':[99]}, 'movie', excluded_genres=[]))

    def test_profile_patch_deduplicates_and_preserves_unrelated_preferences(self):
        self.assertEqual(UserProfileUpdate(minimum_movie_runtime=0,excluded_categories=[99,99,10764]).model_dump(exclude_unset=True),
                         {'minimum_movie_runtime':0,'excluded_categories':[99,10764]})
        for body in ({'minimum_movie_runtime':-1},{'minimum_movie_runtime':1441},{'minimum_movie_runtime':None},
                     {'excluded_categories':[18]},{'excluded_categories':None}):
            with self.assertRaises(ValidationError):UserProfileUpdate(**body)

    def test_browse_sends_type_specific_provider_exclusions_and_movie_runtime(self):
        filters=dict(page=1,genres=[],start=None,end=None,status='',provider=None,region='US',sort='newest',
                     min_runtime=30,excluded_genres=[99,10764,10770])
        movie=remote_params('movie',**filters)
        series=remote_params('series',**filters)
        self.assertEqual(movie['with_runtime.gte'],30)
        self.assertEqual(movie['without_genres'],'99,10770')
        self.assertNotIn('with_runtime.gte',series)
        self.assertEqual(series['without_genres'],'99,10764')


class ProviderFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_category_enrichment_is_bounded_cached_and_keeps_failures_unknown(self):
        from core.catalog_search import _category_evidence, _category_retry
        _category_evidence._store.clear()
        _category_retry._store.clear()
        items = [{'id': 42, 'name': 'The Hour'}]
        with patch('core.tmdb.get_show_light', AsyncMock(return_value={'type': 'Talk Show'})) as read:
            await enrich_search_categories(items, 'series', 'fixture', [10767])
            await enrich_search_categories(items, 'series', 'fixture', [10767])
        read.assert_awaited_once_with(42, api_key='fixture')
        self.assertFalse(matches_result_filters(items[0], 'series', excluded_genres=[10767]))

        _category_evidence._store.clear()
        _category_retry._store.clear()
        failed = [{'id': 43, 'name': 'Offline'}]
        with patch('core.tmdb.get_show_light', AsyncMock(side_effect=OSError('offline'))) as read:
            await enrich_search_categories(failed, 'series', 'fixture', [10767])
            await enrich_search_categories(failed, 'series', 'fixture', [10767])
            self.assertEqual(read.await_count, 1)
            await enrich_search_categories(failed, 'series', 'other-key', [10767])
            self.assertEqual(read.await_count, 2)
        self.assertTrue(matches_result_filters(failed[0], 'series', excluded_genres=[10767]))

    def test_local_query_uses_postgres_word_boundary_for_world_premiere(self):
        from core.browse import local_query
        from sqlalchemy.dialects import postgresql
        compiled = local_query('movie', term='avengers', genres=[], start=None, end=None, status='',
                               provider=None, region='US', sort='score', show_anime=True).compile(
            dialect=postgresql.dialect())
        self.assertIn(r'\yworld\s+premiere[^[:alnum:]_]*$', compiled.params.values())
        self.assertNotIn(r'\bworld\s+premiere[^[:alnum:]_]*$', compiled.params.values())

    async def test_missing_profile_excludes_all_but_saved_empty_selection_is_respected(self):
        result = MagicMock()
        result.first.return_value = None
        db = SimpleNamespace(execute=AsyncMock(return_value=result))
        viewer = SimpleNamespace(id=1)
        self.assertEqual((await result_filters(db, None))['excluded_genres'], default_excluded_categories())
        self.assertEqual((await result_filters(db, viewer))['excluded_genres'], default_excluded_categories())
        result.first.return_value = SimpleNamespace(minimum_movie_runtime=30, excluded_categories=[])
        self.assertEqual((await result_filters(db, viewer))['excluded_genres'], [])


    async def test_slow_search_evidence_does_not_hold_the_response(self):
        async def stalled(identifier, api_key=None):
            await asyncio.Event().wait()

        started = time.monotonic()
        with patch('core.tmdb.get_show_watch_providers', side_effect=stalled):
            await enrich_search_evidence([{'id': 1, 'name': 'War'}], 'war', 'series', 'fixture', 'DE', timeout=.03)
        self.assertLess(time.monotonic() - started, .2)

    async def test_search_evidence_caps_request_count_and_concurrency(self):
        active = peak = calls = 0

        async def provider(identifier, api_key=None):
            nonlocal active, peak, calls
            active += 1
            peak = max(peak, active)
            calls += 1
            try:
                await asyncio.sleep(.01)
                return {'results': {}}
            finally:
                active -= 1

        items = [{'id': index, 'name': f'War {index}', 'vote_count': index} for index in range(1, 17)]
        with patch('core.tmdb.get_show_watch_providers', side_effect=provider):
            await enrich_search_evidence(items, 'war', 'series', 'fixture', 'DE')
        self.assertEqual(calls, 8)
        self.assertLessEqual(peak, 4)

    async def test_search_enrichment_skips_disabled_or_cached_evidence(self):
        items = [{'id': 1, 'name': 'War', 'watch/providers': {'results': {}}},
                 {'id': 2, 'name': 'War Stories'}]
        with patch('core.tmdb.get_show_watch_providers', AsyncMock(return_value={'results': {}})) as offers:
            await enrich_search_evidence(items, 'war', 'series', 'fixture', 'DE', streaming=False)
            offers.assert_not_awaited()
            await enrich_search_evidence(items, 'war', 'series', 'fixture', 'DE', limit=1)
            offers.assert_awaited_once_with(2, api_key='fixture')

    async def test_exact_title_keeps_enrichment_slot_against_popular_partial_matches(self):
        items = [{'id': 1, 'name': 'War Stories', 'vote_count': 100000},
                 {'id': 2, 'name': 'War', 'vote_count': 1}]
        with patch('core.tmdb.get_show_watch_providers', AsyncMock(return_value={'results': {}})) as offers:
            await enrich_search_evidence(items, 'war', 'series', 'fixture', 'DE', limit=1)
        offers.assert_awaited_once_with(2, api_key='fixture')

    async def test_search_enrichment_uses_offer_and_future_release_metadata(self):
        items = [{'id': 42, 'title': 'War', 'vote_count': 10}]
        providers = {'results': {'DE': {'flatrate': [{'provider_id': 1}]}}}
        releases = {'results': [{'iso_3166_1': 'DE', 'release_dates': [
            {'type': 3, 'release_date': '2099-10-01T00:00:00.000Z'}]}]}
        with patch('core.tmdb.get_movie_watch_providers', AsyncMock(return_value=providers)) as offers, \
             patch('core.tmdb.get_movie_release_dates', AsyncMock(return_value=releases)) as dates:
            await enrich_search_evidence(items, 'war', 'movie', 'fixture', 'DE', theatrical=True)
        offers.assert_awaited_once_with(42, api_key='fixture')
        dates.assert_awaited_once_with(42, api_key='fixture')
        self.assertTrue(has_streaming_offer(items[0], 'DE'))
        self.assertEqual(theatrical_dates(items[0], 'DE'), ['2099-10-01'])

    async def test_discover_response_obeys_runtime_and_category_policy(self):
        today = date.today().isoformat()
        filters=dict(genres=[],start=None,end=None,status='',provider=None,region='US',sort='newest',
                     min_runtime=30,excluded_genres=[99])
        with patch('core.tmdb._get', AsyncMock(return_value={'results':[
            {'id':1,'runtime':2,'popularity':80,'release_date':today},
            {'id':2,'runtime':30,'genre_ids':[99],'popularity':80,'release_date':today},
            {'id':3,'runtime':30,'genre_ids':[18],'popularity':80,'release_date':today},
            {'id':4,'genre_ids':[18],'popularity':80,'release_date':today}]})):
            _, rows=await remote_page('', 'movie', 'fixture', filters, 1)
        self.assertEqual({row['id'] for row in rows},{3,4})

    async def test_remote_text_search_enriches_genreless_tv_before_filtering(self):
        filters = dict(genres=[], start=None, end=None, status='', provider=None, region='US', sort='score',
                       min_runtime=0, excluded_genres=[10767], min_votes=0, min_popularity=0,
                       require_release=False, require_poster=False, audience_curation=False,
                       include_returning=True, include_rereleases=False, cinema=False, cinema_country=None)
        payload = {'page': 1, 'total_pages': 1, 'results': [
            {'id': 51, 'name': 'Talk Hour', 'popularity': 10},
            {'id': 52, 'name': 'Drama Hour', 'genre_ids': [18], 'popularity': 9},
        ]}
        with patch('core.title_search.candidates', AsyncMock(return_value=(payload, payload['results']))), \
             patch('core.tmdb.get_show_light', AsyncMock(return_value={'type': 'Talk Show'})) as details:
            _, rows = await remote_page('hour', 'series', 'fixture', filters, 1)
        self.assertEqual([row['id'] for row in rows], [52])
        details.assert_awaited_once_with(51, api_key='fixture')

    async def test_studio_discovery_filters_at_provider_without_extra_detail_calls(self):
        with patch('core.tmdb._get', AsyncMock(return_value={'results':[]})) as fetch:
            await tmdb.discover_movies(with_companies=1,minimum_runtime=30,excluded_genre_ids=[99,10764])
            self.assertEqual(fetch.await_args.kwargs['params']['with_runtime.gte'],30)
            self.assertEqual(fetch.await_args.kwargs['params']['without_genres'],'99')
            await tmdb.discover_shows(with_companies=1,minimum_runtime=30,excluded_genre_ids=[99,10764])
            self.assertNotIn('with_runtime.gte',fetch.await_args.kwargs['params'])
            self.assertEqual(fetch.await_args.kwargs['params']['without_genres'],'99,10764')


class SearchRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from core.catalog_search import _runtime_retry
        _runtime_retry._store.clear()

    async def test_failed_lookup_retries_after_cooldown_and_isolates_credentials(self):
        from core.catalog_search import enrich_search_runtimes, _runtime_retry
        with patch('core.tmdb.get_movie_light', AsyncMock(side_effect=OSError('offline'))) as read:
            await enrich_search_runtimes([{'id': 1}], {}, 'key', min_runtime=30)
            await enrich_search_runtimes([{'id': 1}], {}, 'key', min_runtime=30)
            self.assertEqual(read.await_count, 1)
            await enrich_search_runtimes([{'id': 1}], {}, 'another-key', min_runtime=30)
            self.assertEqual(read.await_count, 2)
            for key, (_, value) in list(_runtime_retry._store.items()):
                _runtime_retry._store[key] = (0, value)
            await enrich_search_runtimes([{'id': 1}], {}, 'key', min_runtime=30)
            self.assertEqual(read.await_count, 3)

    async def test_timeout_defers_batch_but_known_metadata_remains_usable(self):
        from core.catalog_search import enrich_search_runtimes
        async def stalled(*args, **kwargs):
            await asyncio.Event().wait()
        with patch('core.tmdb.get_movie_light', side_effect=stalled) as read:
            items = [{'id': i} for i in range(8)]
            await enrich_search_runtimes(items, {}, 'key', min_runtime=30)
            self.assertEqual(read.await_count, 4)
            await enrich_search_runtimes(items, {}, 'key', min_runtime=30)
            self.assertEqual(read.await_count, 4)
            self.assertTrue(all('runtime' not in item for item in items))
            await enrich_search_runtimes(items, {0: SimpleNamespace(runtime=12, tmdb_data={})}, 'key', min_runtime=30)
            self.assertEqual(items[0]['runtime'], 12)

    async def test_caller_cancellation_does_not_schedule_cooldown(self):
        from core.catalog_search import enrich_search_runtimes, _runtime_retry
        started = asyncio.Event()
        async def stalled(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()
        with patch('core.tmdb.get_movie_light', side_effect=stalled):
            task = asyncio.create_task(enrich_search_runtimes([{'id': 1}], {}, 'key', min_runtime=30))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(_runtime_retry._store)

    async def test_reuses_known_runtime_and_only_fetches_missing_evidence(self):
        from core.catalog_search import enrich_search_runtimes
        items = [{'id': 1}, {'id': 2, 'runtime': 90}, {'id': 3}]
        known = {1: SimpleNamespace(runtime=12, tmdb_data={})}
        with patch('core.tmdb.get_movie_light', AsyncMock(return_value={'runtime': 20})) as read:
            await enrich_search_runtimes(items, known, 'key', min_runtime=30)
        read.assert_awaited_once_with(3, api_key='key')
        self.assertEqual([item['runtime'] for item in items], [12, 90, 20])
        self.assertEqual([item['id'] for item in items if matches_result_filters(item, 'movie', min_runtime=30)], [2])

    async def test_show_all_skips_runtime_reads_and_restores_excluded_categories(self):
        from core.catalog_search import enrich_search_runtimes
        item = {'id': 1, 'runtime': 12, 'genre_ids': [99]}
        self.assertFalse(matches_result_filters(item, 'movie', min_runtime=30, excluded_genres=[99]))
        self.assertTrue(matches_result_filters(item, 'movie', min_runtime=0, excluded_genres=[]))
        with patch('core.tmdb.get_movie_light', AsyncMock()) as read:
            await enrich_search_runtimes([{'id': 1}], {}, 'key', min_runtime=0)
        read.assert_not_awaited()

    async def test_durable_snapshot_runtime_avoids_provider_read(self):
        from core.catalog_search import enrich_search_runtimes
        db = SimpleNamespace(execute=AsyncMock(return_value=[('1', 12)]))
        items = [{'id': 1}]
        with patch('core.tmdb.get_movie_light', AsyncMock()) as read:
            await enrich_search_runtimes(items, {}, 'key', min_runtime=30, db=db)
        read.assert_not_awaited()
        self.assertEqual(items[0]['runtime'], 12)

    async def test_provider_failure_keeps_runtime_unknown(self):
        from core.catalog_search import enrich_search_runtimes
        items = [{'id': 1}]
        with patch('core.tmdb.get_movie_light', AsyncMock(side_effect=OSError('offline'))):
            await enrich_search_runtimes(items, {}, 'key', min_runtime=30)
        self.assertNotIn('runtime', items[0])

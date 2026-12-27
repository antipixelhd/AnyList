"""Title intent regressions and the provider work budget; no database is used."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from sqlalchemy.exc import SQLAlchemyError

os.environ.setdefault('SECRET_KEY', 'title-search-tests')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from core.catalog_search import fuzzy_name_match, fuzzy_remote_terms, search_normalize, search_rank
from core import screen_browse_cache
from core.tmdb import _TTLCache
from core.title_search import candidates, MAX_CORRECTIONS


DOOMSDAY = {'id': 1003596, 'title': 'Avengers: Doomsday', 'popularity': 111.4481, 'vote_count': 0}
BELOW = {'id': 285322, 'name': 'Below', 'popularity': 114.458, 'vote_count': 158}
WAR = {'id': 298852, 'name': 'WAR', 'popularity': 48.9071, 'vote_count': 16}


class TitleRankingTests(unittest.TestCase):
    def test_tmdb_catalogue_projection_keeps_search_attributes_typed(self):
        from core.catalogue_normalize import normalize_tmdb

        work = normalize_tmdb({
            'id': 42, 'title': 'Tenet', 'runtime': 'unknown',
            'popularity': 'unknown', 'vote_count': 'unknown', 'vote_average': 'unknown',
            'genres': 'bad', 'origin_country': 'US', 'production_countries': 'bad',
            'poster_path': None,
        }, 'movie')['work']
        attrs = work['attributes']
        self.assertNotIn('popularity', attrs)
        self.assertNotIn('vote_count', attrs)
        self.assertEqual(attrs['genres'], [])
        self.assertEqual(attrs['origin_countries'], [])
        self.assertEqual(attrs['production_countries'], [])

    def test_catalogue_merge_normalizes_search_attributes_at_write_boundary(self):
        from core.catalogue import merge_fields
        from models.catalogue import CatalogueEntity

        row = CatalogueEntity(kind='series', name='Tenet', attributes={})
        merge_fields(row, {
            'kind': 'series', 'name': 'Tenet',
            'attributes': {
                'popularity': 'unknown', 'vote_count': '250', 'runtime': 52.0,
                'genres': 'bad', 'genre_ids': [18, '10765'],
                'first_air_date': 2020, 'aliases': [{'name': 'Tenet'}],
            },
        }, 'tmdb')
        self.assertNotIn('popularity', row.attributes)
        self.assertEqual(row.attributes['vote_count'], 250)
        self.assertEqual(row.attributes['runtime'], 52)
        self.assertNotIn('genres', row.attributes)
        self.assertEqual(row.attributes['genre_ids'], [18, '10765'])
        self.assertNotIn('first_air_date', row.attributes)

    def test_title_normalization_matches_articles_and_numerals(self):
        self.assertEqual(search_normalize('Witcher 4'), search_normalize('The Witcher IV'))
        self.assertGreater(search_rank('Witcher 4', {'title': 'The Witcher IV', 'popularity': 1}), 70)
        self.assertGreater(search_rank('Witcher 4', {'title': 'The Witcher IV', 'popularity': 1}),
                           search_rank('Witcher 4', {'title': 'The Witcher 40', 'popularity': 1000}))
        self.assertIn('Witcher IV', fuzzy_remote_terms('Witcher 4'))

    def test_close_name_typo_matches_across_contributor_names(self):
        self.assertTrue(fuzzy_name_match('Robert Patterson', 'Robert Pattinson'))
        self.assertFalse(fuzzy_name_match('Robert Patterson', 'Robert Downey'))
        self.assertTrue(fuzzy_name_match('star stark', 'Stark Star'))

    def test_obscure_exact_name_keeps_a_literal_score(self):
        exact = search_rank('rare signal', {'title': 'Rare Signal', 'popularity': .01})
        fuzzy = search_rank('rare signal', {'title': 'Rare Signals Weekly', 'popularity': 1000})
        interior = search_rank('rare signal', {'title': 'Very Rare Signal Weekly', 'popularity': 100000})
        self.assertGreater(exact, 80)
        self.assertGreater(exact, fuzzy)
        self.assertLess(interior - exact, 4.1)

    def test_literal_exact_title_beats_popular_interior_phrase(self):
        # A popular phrase match assists discovery while preserving an exact target.
        rivals = [
            {'title': 'Doomsday', 'popularity': 7.7349, 'vote_count': 1461},
            {'title': 'Superman: Doomsday', 'popularity': 5.1826, 'vote_count': 723},
            {'title': 'DOOMSDAY', 'popularity': 1.6621, 'vote_count': 0},
        ]
        self.assertGreater(max(search_rank('doomsday', item) for item in rivals),
                           search_rank('doomsday', DOOMSDAY))

    def test_specific_avengers_query_does_not_become_franchise_popularity_sort(self):
        rivals = [{'title': title, 'vote_count': 1_000_000, 'popularity': 1_000_000}
                  for title in ('Avengers: Endgame', 'Avengers: Infinity War', 'Avengers: Age of Ultron')]
        for query in ('avengers: doom', 'avengers: dooms', 'avengrs dooms'):
            with self.subTest(query=query):
                self.assertGreater(search_rank(query, DOOMSDAY),
                                   max(search_rank(query, item) for item in rivals))

    def test_new_low_vote_series_are_ranked_by_interest(self):
        self.assertGreater(search_rank('war', WAR), search_rank('war', {'name': 'War', 'vote_count': 1}))
        self.assertGreater(search_rank('below', BELOW),
                           search_rank('below', {'name': 'Below', 'popularity': 12.7806, 'vote_count': 17}))
        self.assertGreater(search_rank('below', BELOW),
                           search_rank('below', {'name': 'Below Deck', 'popularity': 26.4272, 'vote_count': 70}))

    def test_movie_and_series_use_identical_scale_without_poster_requirement(self):
        values = {'popularity': 40, 'vote_count': 100}
        self.assertEqual(search_rank('silo', {'title': 'Silo', **values}),
                         search_rank('silo', {'name': 'Silo', **values}))
        self.assertEqual(search_rank('silo', {'title': 'Silo', **values}),
                         search_rank('silo', {'title': 'Silo', 'poster_path': '/poster', **values}))

    def test_translated_provider_match_retains_relevance(self):
        translated = {'title': 'Spirited Away', 'original_title': '千と千尋の神隠し',
                      'popularity': 50, '_provider_query': 'Chihiros Reise ins Zauberland'}
        self.assertGreater(search_rank('Chihiros Reise ins Zauberland', translated), 35)
        self.assertEqual(search_rank('千と千尋の神隠し', translated),
                         search_rank('Spirited Away', translated))


class CandidateBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Other route tests may have already cached the same provider query.
        self.enterContext(patch.object(screen_browse_cache, '_pages', _TTLCache(8)))

    async def test_normalized_search_reuses_in_flight_work_after_one_caller_abandons(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def provider(*args, **kwargs):
            started.set()
            await finish.wait()
            return {'results': [DOOMSDAY], 'total_pages': 2}

        with patch.object(screen_browse_cache, 'enabled', return_value=True), \
             patch('core.tmdb.search_movies', AsyncMock(side_effect=provider)) as search:
            abandoned = asyncio.create_task(candidates('avengers: doom', 'movie', 'key'))
            await started.wait()
            retained = asyncio.create_task(candidates('  Avengers: Doom  ', 'movie', 'key'))
            await asyncio.sleep(0)
            abandoned.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await abandoned
            finish.set()
            _, rows = await retained
            rows[0]['title'] = 'Edited by one consumer'
            _, cached = await candidates('avengers: doom', 'movie', 'key')
            self.assertEqual(cached[0]['title'], DOOMSDAY['title'])
            self.assertEqual(search.await_count, 1)
            await candidates('avengers: doom', 'movie', 'key', page=2)
            await candidates('avengers: doom', 'movie', 'different-key')
            self.assertEqual(search.await_count, 3)

            started.clear()
            finish.clear()
            orphan = asyncio.create_task(candidates('different search', 'movie', 'key'))
            await started.wait()
            pending, _ = next(iter(screen_browse_cache._pending.values()))
            orphan.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await orphan
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.assertFalse(screen_browse_cache._pending)

    async def test_repeat_miss_reuses_completed_search_but_retries_partial_search(self):
        failures = [RuntimeError('transient correction')]

        async def provider(query, **kwargs):
            if query == 'mutiny' and failures:
                raise failures.pop()
            return {'results': []}

        with patch.object(screen_browse_cache, 'enabled', return_value=True), \
             patch('core.tmdb.search_movies', AsyncMock(side_effect=provider)) as search:
            for attempt in range(3):
                _, rows = await candidates('mutany', 'movie', 'key')
                self.assertEqual(rows, [])
                if attempt == 0:
                    calls = search.await_count
                self.assertEqual(search.await_count, calls * min(attempt + 1, 2))

    async def test_strong_query_uses_one_provider_page_without_metadata_requests(self):
        for kind, row, query, endpoint in (
            ('movie', DOOMSDAY, 'avengers: doom', 'search_movies'),
            ('series', BELOW, 'below', 'search_shows'),
            ('series', WAR, 'war', 'search_shows'),
        ):
            with self.subTest(kind=kind, query=query), \
                 patch('core.tmdb.' + endpoint, AsyncMock(return_value={'results': [row], 'total_pages': 4})) as search, \
                 patch('core.tmdb._get', AsyncMock()) as details:
                data, rows = await candidates(query, kind, 'fixture')
                search.assert_awaited_once_with(query, page=1, api_key='fixture')
                details.assert_not_awaited()
                self.assertEqual(rows[0]['id'], row['id'])
                self.assertEqual(data['total_pages'], 4)

    async def test_typo_corrections_are_bounded_and_recover_missing_letter(self):
        async def response(query, **kwargs):
            return {'results': [DOOMSDAY] if query == 'dooms' else []}
        with patch('core.tmdb.search_movies', AsyncMock(side_effect=response)) as search:
            _, rows = await candidates('avengrs dooms', 'movie', 'fixture')
        self.assertEqual([row['id'] for row in rows], [DOOMSDAY['id']])
        self.assertLessEqual(search.await_count, 1 + MAX_CORRECTIONS)

    async def test_provider_translated_name_is_kept_without_speculative_queries(self):
        row = {'id': 129, 'title': 'Spirited Away', 'original_title': '千と千尋の神隠し',
               'popularity': 50, 'vote_count': 10000}
        query = 'Chihiros Reise ins Zauberland'
        with patch('core.tmdb.search_movies', AsyncMock(return_value={'results': [row]})) as search:
            _, rows = await candidates(query, 'movie', 'fixture')
        search.assert_awaited_once_with(query, page=1, api_key='fixture')
        self.assertEqual([item['id'] for item in rows], [129])

    async def test_correction_does_not_admit_unrelated_popular_titles(self):
        async def response(query, **kwargs):
            return {'results': [] if query == 'mutany' else [
                {'id': 1, 'title': 'Avengers', 'popularity': 100000},
                {'id': 2, 'title': 'Mutiny', 'popularity': 50}]}
        with patch('core.tmdb.search_movies', AsyncMock(side_effect=response)):
            _, rows = await candidates('mutany', 'movie', 'fixture')
        self.assertEqual([item['id'] for item in rows], [2])

    async def test_obscure_exact_title_preserves_literal_without_speculative_corrections(self):
        literal = {'id': 1, 'title': 'Mutany', 'popularity': .01, 'vote_count': 0}
        corrected = {'id': 2, 'title': 'Mutiny', 'popularity': 80, 'vote_count': 20}
        async def response(query, **kwargs):
            return {'results': [literal] if query == 'mutany' else [corrected] if query == 'mutiny' else []}
        with patch('core.tmdb.search_movies', AsyncMock(side_effect=response)) as search:
            _, rows = await candidates('mutany', 'movie', 'fixture')
        search.assert_awaited_once_with('mutany', page=1, api_key='fixture')
        self.assertEqual([row['id'] for row in rows], [literal['id']])
        self.assertGreater(search_rank('mutany', literal), search_rank('mutany', corrected))

    async def test_later_pages_never_expand_typos_and_provider_limit_stops_requests(self):
        with patch('core.tmdb.search_shows', AsyncMock(return_value={'results': []})) as search:
            await candidates('mutany', 'series', 'fixture', page=2)
            search.assert_awaited_once_with('mutany', page=2, api_key='fixture')
            data, rows = await candidates('mutany', 'series', 'fixture', page=501)
        self.assertEqual(search.await_count, 1)
        self.assertEqual(rows, [])
        self.assertEqual(data['total_pages'], 500)


class QuickLocalFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_compact_projection_failure_uses_entity_query(self):
        from core import quick_local

        row = SimpleNamespace(
            id=42, kind='series', name='Tenet Stories', image_url=None,
            attributes={'popularity': 40, 'vote_count': 500}, native='4242',
        )
        execute_result = SimpleNamespace(all=lambda: [row])
        db = SimpleNamespace(
            bind=SimpleNamespace(dialect=SimpleNamespace(name='postgresql')),
            scalar=AsyncMock(return_value='public'),
            execute=AsyncMock(return_value=execute_result),
            rollback=AsyncMock(),
        )
        from core import local_search_ram
        entity = SimpleNamespace(
            id=42, kind='series', name='Tenet Stories', image_url=None,
            attributes={'popularity': 40, 'vote_count': 500},
        )
        with patch.object(local_search_ram, 'make_key', return_value=None), \
             patch('core.title_search_index.cts_available', AsyncMock(return_value=True)), \
             patch('core.title_search_index.fetch_quick_titles_cts',
                   AsyncMock(side_effect=SQLAlchemyError('stale projection'))), \
             patch('core.title_search_index.fetch_screen_candidates_fast',
                   AsyncMock(return_value=([(entity, {'tmdb.series': '4242'})], False))):
            rows = await quick_local.title_candidates(db, 'Tenet', ('series',))

        self.assertEqual([item.name for item in rows], ['Tenet Stories'])
        db.rollback.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()

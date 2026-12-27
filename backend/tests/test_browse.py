"""Discovery filter, paging and viewer-state regression tests."""

import os
import unittest
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "browse-tests-only")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from core.browse import (
    matches,
    metadata_fields,
    remote_page,
    imdb_page,
    remote_params,
    section_specs,
)
from core.browse_series_seasons import attach_ranked_seasons, ranked_season
from db import get_db
from dependencies import get_current_user, get_optional_user, get_current_user_or_api_key
from models import GlobalSettings, Media, User, UserProfileData
from models.base import MediaType
from models.tracking import TrackedEntry
from routers.tracking import browse_ids, router

FILTERS = dict(
    genres=[],
    start=None,
    end=None,
    status="",
    provider=None,
    region="US",
    sort="popular",
)


class FilterTests(unittest.TestCase):
    def test_ranked_season_prefers_the_active_season_and_uses_its_premiere(self):
        data = {
            'status': 'Returning Series',
            'first_air_date': '2012-01-01',
            'seasons': [
                {'season_number': 0, 'air_date': '2025-03-16', 'name': 'Specials'},
                {'season_number': 2, 'air_date': '2025-02-01', 'episode_count': 8, 'name': 'A New Start'},
                {'season_number': 3, 'air_date': '2025-03-08', 'episode_count': 8},
                {'season_number': 4, 'air_date': '2025-07-01', 'episode_count': 8},
            ],
            'next_episode_to_air': {'season_number': 2, 'episode_number': 7, 'air_date': '2025-03-22'},
        }
        today = date(2025, 3, 17)
        self.assertEqual(ranked_season(data, today=today),
                         {'number': 2, 'name': 'A New Start', 'date': '2025-02-01'})
        del data['next_episode_to_air']
        self.assertEqual(ranked_season(data, today=today), {'number': 3, 'date': '2025-03-08'})

    def test_ranked_season_does_not_pass_off_the_series_date_as_a_later_premiere(self):
        data = {'first_air_date': '2010-03-01',
                'seasons': [{'season_number': 2, 'name': 'Second Act'}],
                'last_episode_to_air': {'season_number': 2, 'episode_number': 6, 'air_date': '2025-01-10'}}
        self.assertEqual(ranked_season(data, today=date(2025, 3, 17)), {'number': 2, 'name': 'Second Act'})
        self.assertIsNone(ranked_season({'first_air_date': '2010-03-01'}, today=date(2025, 3, 17)))

    def test_ranked_season_can_show_an_announced_first_season_before_it_airs(self):
        data = {'status': 'In Production', 'first_air_date': '2025-12',
                'seasons': [{'season_number': 1, 'name': 'First Arc'}]}
        today = date(2025, 3, 17)
        self.assertEqual(ranked_season(data, today=today),
                         {'number': 1, 'name': 'First Arc', 'date': '2025-12'})
        del data['first_air_date']
        self.assertEqual(ranked_season(data, today=today), {'number': 1, 'name': 'First Arc'})
        cached = {'seasons': [{'season_number': 2, 'air_date': '2025-01-03'}]}
        self.assertEqual(ranked_season(data, cached, today=today), {'number': 2, 'date': '2025-01-03'})

    def test_provider_vote_prefilter_does_not_eliminate_popularity_qualifiers(self):
        params = remote_params('movie', page=1, **FILTERS, min_votes=250, min_popularity=25)
        self.assertNotIn('vote_count.gte', params)
        params = remote_params('movie', page=1, **FILTERS, min_votes=250, min_popularity=0)
        self.assertEqual(params['vote_count.gte'], 250)

    def test_upcoming_titles_survive_vote_floor_in_any_and_upcoming(self):
        predicate={k:v for k,v in FILTERS.items() if k!='sort'}
        for kind,field in [('movie','release_date'),('series','first_air_date')]:
            item={field:'2099-12-01','vote_count':0,'status':'Returning Series'}
            self.assertTrue(matches(item,media_type=kind,**predicate))
            self.assertTrue(matches(item,media_type=kind,**{**predicate,'status':'upcoming'}))

    def test_airing_requires_started_season_and_future_episode_returning_excludes_it(self):
        predicate={k:v for k,v in FILTERS.items() if k!='sort'}
        active={'status':'Returning Series','first_air_date':'2020-01-01',
                'seasons':[{'season_number':1,'episode_count':8,'air_date':'2020-01-01'}],
                'next_episode_to_air':{'season_number':1,'episode_number':5,'air_date':'2099-01-01'}}
        for item,airing in [(active,True),({**active,'seasons':[{'season_number':1,'episode_count':8,'air_date':'2099-01-01'}]},False),
                            ({**active,'last_episode_to_air':active['next_episode_to_air']},False)]:
            for status,expected in [('airing',airing),('returning',not airing)]:
                self.assertEqual(matches(item,media_type='series',**{**predicate,'status':status}),expected)

    def test_tmdb_score_does_not_use_imdb_score(self):
        predicate = {k: v for k, v in FILTERS.items() if k != 'sort'}
        self.assertFalse(matches({'vote_average': 7.4, 'imdb_score': 9}, media_type='movie', min_score=7.5, **predicate))
        self.assertTrue(matches({'vote_average': 7.5, 'imdb_score': 1}, media_type='movie', min_score=7.5, **predicate))
        self.assertEqual(remote_params('movie', page=1, **{**FILTERS, 'sort': 'newest', 'min_score': 7.5})['vote_average.gte'], 7.5)

    def test_malformed_tmdb_score_does_not_abort_local_search(self):
        predicate = {k: v for k, v in FILTERS.items() if k != 'sort'}
        self.assertTrue(matches({'vote_average': 'unknown'}, media_type='series', **predicate))
        self.assertFalse(matches({'vote_average': 'unknown'}, media_type='series', min_score=7.5, **predicate))


    def test_country_cinema_evidence_cannot_fall_back_to_other_countries(self):
        from core.cinema_releases import has_cinema_release
        # The Runner: digital in Germany/US, theatrical in other territories.
        raw={'release_dates':{'results':[
            {'iso_3166_1':'DE','release_dates':[{'type':4,'release_date':'2020-01-01'}]},
            {'iso_3166_1':'US','release_dates':[{'type':4,'release_date':'2020-01-01'}]},
            {'iso_3166_1':'RU','release_dates':[{'type':3,'release_date':'2020-01-01'}]},
            {'iso_3166_1':'GB','release_dates':[{'type':2,'release_date':'2099-01-01'}]}]}}
        stored=metadata_fields(raw)
        for evidence in (raw,stored):
            self.assertTrue(has_cinema_release(evidence))
            self.assertTrue(has_cinema_release(evidence,'RU'))
            for country in ('DE','US','GB','FR'):self.assertFalse(has_cinema_release(evidence,country))
        self.assertFalse(has_cinema_release({'theatrical_release_dates':['2020-01-01']},'DE'))
        filters={**FILTERS,'cinema':True,'cinema_country':'DE','sort':'newest','provider':8,'region':'US'}
        params=remote_params('movie',page=1,**filters)
        self.assertEqual(params['region'],'DE');self.assertEqual(params['watch_region'],'US')
        self.assertFalse(matches(raw,media_type='movie',**{k:v for k,v in filters.items() if k!='sort'}))

    def test_account_country_validation_preserves_partial_update(self):
        from schemas import UserProfileUpdate
        from pydantic import ValidationError
        self.assertEqual(UserProfileUpdate(country='de').model_dump(exclude_unset=True),{'country':'DE'})
        self.assertEqual(UserProfileUpdate(country=None).model_dump(exclude_unset=True),{'country':None})
        for value in ('XX','Germany','','123'):
            with self.assertRaises(ValidationError):UserProfileUpdate(country=value)

    def test_cinema_requires_past_theatrical_evidence_in_any_country(self):
        predicate={k:v for k,v in FILTERS.items() if k!='sort'}
        def item(types):
            return {'release_dates':{'results':[{'iso_3166_1':'GB','release_dates':types}]}}
        for kind in (2,3):
            self.assertTrue(matches(item([{'type':kind,'release_date':'2020-01-01T00:00:00Z'}]),media_type='movie',cinema=True,**predicate))
        for rows in ([{'type':4,'release_date':'2020-01-01'}],[{'type':1,'release_date':'2020-01-01'}],
                     [{'type':3,'release_date':'2099-01-01'}],[{'type':3,'release_date':'invalid'}],[]):
            self.assertFalse(matches(item(rows),media_type='movie',cinema=True,**predicate))
        self.assertTrue(matches(item([{'type':4,'release_date':'2020-01-01'},{'type':2,'release_date':'2021-01-01'}]),media_type='movie',cinema=True,**predicate))
        self.assertTrue(matches({},media_type='series',cinema=True,**predicate))
        params=remote_params('movie',page=2,cinema=True,**{**FILTERS,'sort':'newest'})
        self.assertEqual(params['with_release_type'],'2|3');self.assertNotIn('region',params)
        self.assertEqual(params['release_date.lte'],date.today().isoformat())

    def test_stored_cinema_dates_are_sorted_deduplicated_and_keep_future_evidence(self):
        self.assertNotIn('theatrical_release_dates',metadata_fields({'title':'Partial metadata'}))
        result=metadata_fields({'release_dates':{'results':[{'iso_3166_1':'GB','release_dates':[
            {'type':3,'release_date':'2099-01-01'},{'type':2,'release_date':'2020-01-01'},
            {'type':3,'release_date':'2020-01-01T00:00:00Z'},{'type':4,'release_date':'2019-01-01'}]}]}})
        self.assertEqual(result['theatrical_release_dates'],['2020-01-01','2099-01-01'])
    def test_browse_sections_include_only_the_four_discovery_categories(self):
        self.assertEqual(
            [title for title, _ in section_specs()],
            ["Trending now", "Newest", "All-time popular", "Highest rated"],
        )



    def test_newest_sorts_released_titles_without_a_season_boundary(self):
        for today in [date(2024, 2, 29), date(2026, 12, 31)]:
            values = section_specs(today)[1][1]
            self.assertEqual(values, {"sort": "newest", "end": today.isoformat()})
            for media_type, sort_field in [("movie", "primary_release_date"), ("series", "first_air_date")]:
                params = remote_params(media_type, page=1, **{**FILTERS, **values})
                self.assertEqual(params["sort_by"], f"{sort_field}.desc")
                self.assertEqual(params[f"{sort_field}.lte"], today.isoformat())

    def test_filters_use_and_for_multiple_genres(self):
        params = remote_params(
            "series",
            page=3,
            **{
                **FILTERS,
                "genres": [18, 35],
                "status": "airing",
                "provider": 8,
                "region": "DE",
                "start": "2020-01-01",
                "end": "2025-12-31",
                "sort": "newest",
            },
        )
        self.assertEqual(params["with_genres"], "18,35")
        self.assertEqual(params["first_air_date.gte"], "2020-01-01")
        self.assertEqual(params["with_status"], "0")
        self.assertEqual(params["with_watch_providers"], 8)
        self.assertEqual(params["watch_region"], "DE")
        self.assertEqual(params["sort_by"], "first_air_date.desc")

    def test_upcoming_movies_start_after_today(self):
        params = remote_params(
            "movie", page=1, **{**FILTERS, "status": "upcoming", "sort": "oldest"}
        )
        self.assertEqual(
            params["primary_release_date.gte"],
            (date.today() + timedelta(days=1)).isoformat(),
        )

    def test_detail_search_respects_every_filter_and_excludes_rentals(self):
        item = {
            "genres": [{"id": 18}, {"id": 35}],
            "first_air_date": "2021-02-03",
            "status": "Returning Series",
            "seasons": [{"season_number":1,"episode_count":8,"air_date":"2020-01-01"}],
            "next_episode_to_air": {"season_number":1,"episode_number":3,"air_date":"2099-01-01"},
            "watch/providers": {
                "results": {
                    "DE": {"flatrate": [{"provider_id": 8}]},
                    "US": {"rent": [{"provider_id": 8}]},
                }
            },
        }
        predicate = {k: v for k, v in FILTERS.items() if k != "sort"}
        predicate.update(
            genres=[18, 35],
            start="2020-01-01",
            end="2022-01-01",
            status="airing",
            provider=8,
            region="DE",
        )
        self.assertTrue(matches(item, media_type="series", **predicate))
        for changes in [
            {"genres": [18, 80]},
            {"region": "US"},
            {"start": "2022-01-01"},
            {"status": "finished"},
        ]:
            self.assertFalse(
                matches(item, media_type="series", **{**predicate, **changes})
            )

    def test_metadata_keeps_regions_for_local_browsing(self):
        result = metadata_fields(
            {
                "vote_count": 250,
                "watch/providers": {
                    "results": {"US": {"flatrate": [{"provider_id": 8}]}}
                },
            }
        )
        self.assertEqual(result["vote_count"], 250)
        self.assertEqual(
            result["watch_providers"]["US"]["flatrate"][0]["provider_id"], 8
        )

    def test_filter_ids_are_bounded_and_deduplicated(self):
        self.assertEqual(browse_ids("18,35,18"), [18, 35])
        from fastapi import HTTPException

        for value in [
            "0",
            "-1",
            "hello",
            "2147483647",
            ",".join(str(i) for i in range(1, 14)),
        ]:
            with self.assertRaises(HTTPException):
                browse_ids(value)


class RemotePagingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from core import screen_browse_cache, tmdb
        self.enterContext(patch.object(screen_browse_cache, '_pages', tmdb._TTLCache(8)))

    async def test_optional_light_season_reads_preserve_ranked_rows_on_provider_failure(self):
        rows = [{'id': None, 'tmdb_id': 10}, {'id': None, 'tmdb_id': 20}]
        db = AsyncMock()
        with patch('core.tmdb.get_show_light', AsyncMock(side_effect=[
                httpx.ConnectError('temporarily unavailable'),
                {'seasons': [{'season_number': 4, 'air_date': '2020-04-15'}]},
        ])) as light:
            await attach_ranked_seasons(db, rows, {}, {}, 'fixture')
        self.assertEqual(rows, [{'id': None, 'tmdb_id': 10},
                                {'id': None, 'tmdb_id': 20, 'series_season': {'number': 4, 'date': '2020-04-15'}}])
        db.commit.assert_awaited_once()
        self.assertEqual([call.args[0] for call in light.await_args_list], [10, 20])

    async def test_ranked_feeds_use_known_tmdb_floors_without_loading_missing_details(self):
        feed = [{'id': i, 'title': f'Ranked {i}', 'imdb_votes': 1000,
                 'imdb_id': f'tt{i}', 'imdb_score': 8, 'runtime': 100} for i in range(1, 31)]
        feed[0].update(popularity=1, vote_count=1)
        for kind in ('movie', 'series'):
            for sort in ('trending', 'popular', 'score'):
                with patch('core.mdblist_discovery.ranked_rows', AsyncMock(return_value=(feed, False))), \
                     patch('core.tmdb.get_movie_light', AsyncMock()) as movie, \
                     patch('core.tmdb.get_show_light', AsyncMock()) as show:
                    filters = {**FILTERS, 'sort': sort, 'min_popularity': 25, 'min_votes': 100000}
                    first, rows = await imdb_page(kind, None, filters, 1, mdblist_key='mdb')
                    self.assertEqual([row['id'] for row in rows], list(range(2, 26)))
                    self.assertTrue(first['has_more'])
                    following, remaining = await imdb_page(kind, None, filters, 2, mdblist_key='mdb')
                    self.assertEqual([row['id'] for row in remaining], list(range(26, 31)))
                    self.assertFalse(following['has_more'])
                    movie.assert_not_awaited()
                    show.assert_not_awaited()

    async def test_curated_search_finishes_candidate_pool_without_false_load_more(self):
        data = {'total_pages': 181, 'results': [{'id': 1, 'title': 'Ten Stories', 'popularity': 2}]}
        with patch('core.tmdb.search_movies', AsyncMock(return_value=data)) as read:
            final, rows = await remote_page('ten', 'movie', 'key', {**FILTERS, 'min_popularity': 25}, 6)
            self.assertEqual(rows, [])
            self.assertFalse(final['has_more'])
            self.assertTrue(final['partial'])
            self.assertFalse(final['provider_more'])
            read.reset_mock()
            beyond, rows = await remote_page('ten', 'movie', 'key', {**FILTERS, 'min_popularity': 25}, 7)
            read.assert_not_awaited()
            self.assertFalse(beyond['has_more'])
            broad, rows = await remote_page('ten', 'movie', 'key', {**FILTERS, 'min_popularity': 0}, 7)
            self.assertTrue(broad['has_more'])
            self.assertFalse(broad['partial'])
            self.assertEqual(len(rows), 1)

    async def test_expensive_search_filters_only_enrich_candidates_without_known_exclusions(self):
        raw=[{'id':1,'title':'Match popular','popularity':80,'genre_ids':[18]},
             {'id':2,'title':'Match obscure','popularity':2,'genre_ids':[18]},
             {'id':3,'title':'Match excluded','popularity':80,'genre_ids':[99]},
             {'id':4,'title':'Match unknown'}]
        async def detail(identifier, **kwargs):
            return {'id':identifier,'title':'Match','popularity':80,'runtime':100,
                    'watch/providers':{'results':{'US':{'flatrate':[{'provider_id':8}]}}}}
        with patch('core.tmdb.search_movies',AsyncMock(return_value={'total_pages':1,'results':raw})), \
             patch('core.tmdb.get_movie',AsyncMock(side_effect=detail)) as read:
            _,rows=await remote_page('Match','movie','key',
                {**FILTERS,'provider':8,'min_popularity':25,'excluded_genres':[99]},1)
        self.assertEqual({call.args[0] for call in read.await_args_list},{1,4})
        self.assertEqual({row['id'] for row in rows},{1,4})

    async def test_detail_budget_filters_then_ranks_appended_correction_candidates(self):
        # Twenty direct-query candidates precede the typo correction matches.
        # Cheap exclusions must not spend the budget, and relevance must decide
        # which eligible candidates receive the remaining bounded detail reads.
        for excluded in (False, True):
            with self.subTest(excluded=excluded):
                raw = [{'id': i, 'title': 'Unrelated', 'popularity': 30,
                        'genre_ids': [99] if excluded else [18]} for i in range(1, 21)]
                raw += [{'id': 21, 'title': 'Silo', 'popularity': 100, 'genre_ids': [18]},
                        {'id': 22, 'title': 'Silo returns', 'popularity': 80, 'genre_ids': [18]}]

                async def detail(identifier, **kwargs):
                    return {**next(row for row in raw if row['id'] == identifier),
                            'watch/providers': {'results': {'US': {'flatrate': [{'provider_id': 8}]}}}}

                with patch('core.title_search.candidates', AsyncMock(return_value=({'total_pages': 1}, raw))), \
                     patch('core.tmdb.get_movie', AsyncMock(side_effect=detail)) as read:
                    _, rows = await remote_page('Silo', 'movie', 'key',
                        {**FILTERS, 'provider': 8, 'min_popularity': 25, 'excluded_genres': [99]}, 1)
                self.assertEqual([row['id'] for row in rows[:2]], [21, 22])
                self.assertEqual(read.await_count, 2 if excluded else 20)

    async def test_single_letter_search_does_not_scan_large_ranked_catalogue(self):
        feed=[{'id':i,'title':f'A movie {i}','imdb_votes':500} for i in range(1,10001)]
        with patch('core.tmdb.search_movies',AsyncMock(return_value={'total_pages':500,'results':[]})) as search, \
             patch('core.mdblist_discovery.ranked_rows',AsyncMock(return_value=(feed,False))) as ranked:
            first,rows=await remote_page('a','movie','fixture',FILTERS,1,mdblist_key='fixture')
            self.assertLessEqual(len(rows),24)
            self.assertEqual(first['feed_next'],-1)
            self.assertTrue(first['has_more'])
            next_data,next_rows=await remote_page('a','movie','fixture',FILTERS,501,mdblist_key='fixture')
        self.assertEqual(search.await_count,1)  # No typo expansion or provider fanout for one letter.
        ranked.assert_not_awaited()
        self.assertEqual(next_rows,[])
        self.assertFalse(next_data['has_more'])

    async def test_title_search_does_not_scan_cached_ranked_catalogue(self):
        feed=[{'id':2,'title':'Digger','imdb_votes':500}, {'id':3,'title':'Unrelated','imdb_votes':500}]
        with patch('core.tmdb.search_movies',AsyncMock(return_value={'total_pages':1,'results':[{'id':1,'title':'The Dig','vote_count':500}]})) as search, \
             patch('core.mdblist_discovery.ranked_rows',AsyncMock(return_value=(feed,False))) as ranked:
            _,rows=await remote_page('dig','movie','fixture',FILTERS,1,mdblist_key='fixture')
        self.assertEqual({row['title'] for row in rows},{'The Dig'})
        ranked.assert_not_awaited()
        self.assertLessEqual(search.await_count,3)

    async def test_provider_alias_matches_are_retained_when_display_title_differs(self):
        with patch('core.tmdb.search_movies',AsyncMock(return_value={'total_pages':1,'results':[
                {'id':1,'title':'Tenet','vote_count':500}, {'id':2,'title':'Different localized title','original_title':'別の題名','vote_count':500}]})):
            _,rows=await remote_page('tene','movie','fixture',FILTERS,1)
        self.assertEqual([row['title'] for row in rows],['Tenet','Different localized title'])

    async def test_strong_search_reads_one_page_and_keeps_provider_continuation(self):
        async def search(term, page=1, **kwargs):
            return {'total_pages':3,'results':[{'id':page,'title':f'Guardian {page}','vote_count':999,'popularity':50},
                                              {'id':1,'title':'Guardian','vote_count':999,'popularity':50}]}
        with patch('core.tmdb.search_movies',AsyncMock(side_effect=search)) as fetch:
            data,rows=await remote_page('guardian','movie','fixture',FILTERS,1)
        self.assertEqual([call.kwargs['page'] for call in fetch.await_args_list],[1])
        self.assertEqual([row['id'] for row in rows],[1])
        self.assertTrue(data['has_more']);self.assertEqual(data['page'],1)

    async def test_cinema_feed_keeps_rank_order_and_fills_pages_after_filtering(self):
        rows=[{'id':i,'type':'movie','imdb_id':f'tt{i}','imdb_score':8,'imdb_votes':1000} for i in range(1,61)]
        async def detail(identifier,api_key):
            return {'id':identifier,'release_dates':{'results':[{'iso_3166_1':'JP','release_dates':[
                {'type':3 if identifier%2==0 else 4,'release_date':'2020-01-01'}]}]}}
        with patch('core.mdblist_discovery.ranked_rows',AsyncMock(return_value=(rows,False))),patch(
            'core.tmdb.get_movie',AsyncMock(side_effect=detail)):
            first,items=await imdb_page('movie','fixture',{**FILTERS,'cinema':True},1,mdblist_key='fixture')
            second,more=await imdb_page('movie','fixture',{**FILTERS,'cinema':True},2,mdblist_key='fixture')
        self.assertEqual([r['id'] for r in items],list(range(2,49,2)))
        self.assertEqual([r['id'] for r in more],list(range(50,61,2)))
        self.assertTrue(first['has_more']);self.assertFalse(second['has_more'])

    async def test_cinema_search_excludes_future_digital_and_unknown_releases(self):
        async def detail(identifier,api_key):
            return {'id':identifier,'release_dates':{'results':[{'release_dates':[
                {'type':3 if identifier!=2 else 4,'release_date':'2099-01-01' if identifier==3 else '2020-01-01'}]}]}}
        with patch('core.tmdb.search_movies',AsyncMock(return_value={'results':[{'id':i,'title':'Title'} for i in range(1,4)],'total_pages':1})),patch(
            'core.tmdb.get_movie',AsyncMock(side_effect=detail)):
            _,items=await remote_page('title','movie','fixture',{**FILTERS,'cinema':True},1)
        self.assertEqual([r['id'] for r in items],[1])
    async def test_low_vote_titles_survive_feed_pagination_and_detail_fetch(self):
        rows = [{"id": i, "imdb_id": f"tt{i}", "imdb_score": 8, "imdb_votes": 249 if i < 30 else 250} for i in range(60)]
        async def detail(identifier, api_key):
            return {"id": identifier, "vote_count": 1, "watch/providers": {"results": {"US": {"flatrate": [{"provider_id": 8}]}}}}
        with patch("core.mdblist_discovery.ranked_rows", AsyncMock(return_value=(rows, False))), patch("core.tmdb.get_movie", AsyncMock(side_effect=detail)):
            first, items = await imdb_page("movie", "key", {**FILTERS, "provider": 8, }, 1, mdblist_key="mdb")
            second, more = await imdb_page("movie", "key", {**FILTERS, "provider": 8, }, 2, mdblist_key="mdb")
        self.assertEqual([item["id"] for item in items], list(range(0, 24)))
        self.assertEqual([item["id"] for item in more], list(range(24, 48)))
        self.assertTrue(first["has_more"])
        self.assertTrue(second["has_more"])

    async def test_browse_search_includes_low_vote_and_unknown_counts(self):
        with patch("core.tmdb.search_movies", AsyncMock(return_value={"results": [
            {"id": 1, "title":"Title One", "vote_count": 249}, {"id": 2, "title":"Title Two", "vote_count": 250}, {"id": 3,"title":"Title Three"}], "total_pages": 2})):
            data, items = await remote_page("title", "movie", "key", FILTERS, 1)
        self.assertEqual([item["id"] for item in items], [1, 2, 3])
        self.assertEqual(data["total_pages"], 2)

    async def test_browse_search_keeps_new_exact_series_title(self):
        with patch('core.tmdb.search_shows', AsyncMock(return_value={'results': [
            {'id': 1, 'name': 'War Stories', 'vote_count': 12},
            {'id': 2, 'name': 'War', 'vote_count': 12},
        ], 'total_pages': 1})):
            _, items = await remote_page('war', 'series', 'key', FILTERS, 1)
        self.assertEqual([item['id'] for item in items], [1, 2])

    async def test_filtered_feed_is_paged_after_matching_and_excluding_anime(self):
        rows = [
            {"id": i, "type": "movie", "imdb_id": f"tt{i}", "imdb_score": 8,
             "imdb_votes": 100000, "genre_ids": [18] if i >= 30 else [35],
             "release_date": "2026-01-01", "original_language": "en"}
            for i in range(80)
        ]
        rows[30].update(genre_ids=[18, 16], original_language="ja")
        rows[31]["adult"] = True
        with patch("core.mdblist_discovery.ranked_rows", AsyncMock(return_value=(rows, False))) as feed:
            pages = [await remote_page("", "movie", None,
                     {**FILTERS, "genres": [18]}, page, mdblist_key="mdb", show_anime=False)
                     for page in (1, 2)]
        feed.assert_awaited_with("movie", "popular", "mdb")
        self.assertEqual([i["id"] for i in pages[0][1]], list(range(32, 56)))
        self.assertEqual([i["id"] for i in pages[1][1]], list(range(56, 80)))
        self.assertTrue(pages[0][0]["has_more"])
        self.assertFalse(pages[1][0]["has_more"])

    async def test_ranked_preview_reuses_prepared_page_after_process_cache_reset(self):
        from core import screen_browse_cache
        from core.release_snapshots import ReleaseSnapshots
        from core.tmdb import _TTLCache

        feed = [{'id': 42, 'title': 'Ranked title', 'imdb_votes': 100000}]
        with TemporaryDirectory() as root, \
             patch.object(screen_browse_cache, 'enabled', return_value=True), \
             patch.object(screen_browse_cache, '_pages', _TTLCache(8)), \
             patch.object(screen_browse_cache, '_files', ReleaseSnapshots(lambda: Path(root),
                          accept=screen_browse_cache.valid_page, max_age=screen_browse_cache.TTL)), \
             patch('core.mdblist_discovery.ranked_rows', AsyncMock(return_value=(feed, False))) as source:
            first = await remote_page('', 'movie', None, FILTERS, 1, mdblist_key='mdb')
            self.assertEqual(await remote_page('', 'movie', None, FILTERS, 1, mdblist_key='mdb'), first)
            with patch.object(screen_browse_cache, '_pages', _TTLCache(8)):
                self.assertEqual(await remote_page('', 'movie', None, FILTERS, 1, mdblist_key='mdb'), first)
            source.assert_awaited_once()
            await remote_page('', 'movie', None, FILTERS, 2, mdblist_key='mdb')
            await remote_page('', 'movie', None, {**FILTERS, 'genres': [18]}, 1, mdblist_key='mdb')
            await remote_page('', 'movie', None, FILTERS, 1, mdblist_key='separate-key')
            self.assertEqual(source.await_count, 4)

    async def test_streaming_filter_scans_past_unmatched_first_page(self):
        rows = [{"id": i, "type": "movie", "imdb_id": f"tt{i}", "imdb_score": 8,
                 "imdb_votes": 100000, "genre_ids": []} for i in range(1, 60)]
        async def detail(identifier, api_key):
            return {"id": identifier, "watch/providers": {"results": {"US": {
                "flatrate": [{"provider_id": 8 if identifier > 24 else 9}]}}}}
        with patch("core.mdblist_discovery.ranked_rows", AsyncMock(return_value=(rows, False))), patch(
            "core.tmdb.get_movie", AsyncMock(side_effect=detail)
        ):
            first, items = await imdb_page("movie", "tmdb", {**FILTERS, "provider": 8},
                                             1, mdblist_key="mdb")
            second, more = await imdb_page("movie", "tmdb", {**FILTERS, "provider": 8},
                                             2, mdblist_key="mdb")
        self.assertEqual([i["id"] for i in items], list(range(25, 49)))
        self.assertEqual([i["id"] for i in more], list(range(49, 60)))
        self.assertTrue(first["has_more"])
        self.assertFalse(second["has_more"])

    async def test_filtered_search_preserves_provider_continuation_without_draining(
        self,
    ):
        with (
            patch(
                "core.tmdb.search_shows",
                AsyncMock(return_value={"results": [{"id": 1}], "total_pages": 3}),
            ) as search,
            patch(
                "core.tmdb.get_show",
                AsyncMock(return_value={"id": 1, "status": "Ended"}),
            ),
        ):
            data, items = await remote_page(
                "series", "series", "key", {**FILTERS, "status": "airing"}, 2
            )
        self.assertEqual([call.kwargs["page"] for call in search.await_args_list], [2])
        self.assertEqual(data["page"], 2)
        self.assertTrue(data["has_more"])
        self.assertEqual(data["total_pages"], 3)
        self.assertEqual(items, [])


class BrowseFilterApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = AsyncMock()
        self.db.scalar.return_value = None
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        self.db.execute.return_value = result
        app = FastAPI()
        app.include_router(router, prefix="/tracking")
        async def session():
            yield self.db
        app.dependency_overrides[get_db] = session
        app.dependency_overrides[get_optional_user] = lambda: None
        app.dependency_overrides[get_current_user_or_api_key] = lambda: User(id=1, username='browse-test', password_hash='unused')
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        for target, value in [
            ("routers.tracking.catalog_access", None),
            ("routers.tracking.anime_is_visible", True),
            ("core.settings_store.get_user_tmdb_key", "key"),
            ("core.external_scores.effective_mdblist_key", None),
            ("core.tracking_editor.attach_editor_context", None),
        ]:
            replacement = patch(target, AsyncMock(return_value=value))
            replacement.start()
            self.addCleanup(replacement.stop)

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_cached_browse_context_refreshes_viewer_state_without_discovery(self):
        async def attach(_db, viewer, rows):
            self.assertEqual(viewer.id, 1)
            self.assertIsNone(rows[0]['id'])
            rows[0].update(list_status='watching', score=8, entry={'status': 'watching'})
        with patch('core.tracking_editor.attach_editor_context', AsyncMock(side_effect=attach)) as context, \
             patch('core.browse.browse_page', AsyncMock()) as discovery:
            response = await self.client.post('/tracking/browse/context', json={
                'items': [{'id': 999, 'tmdb_id': 12, 'type': 'movie'}],
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertEqual(response.json()['items'][0]['list_status'], 'watching')
        self.assertEqual(context.await_count, 1)
        discovery.assert_not_awaited()
        too_many = await self.client.post('/tracking/browse/context', json={
            'items': [{'tmdb_id': index + 1, 'type': 'movie'} for index in range(81)],
        })
        self.assertEqual(too_many.status_code, 422)

    async def test_quick_search_broadening_only_relaxes_personal_curation(self):
        with patch('core.browse.browse_page', AsyncMock(return_value={'results': [], 'has_more': False})) as browse, \
             patch('routers.tracking.result_filters', AsyncMock(return_value={'min_runtime': 30, 'excluded_genres': [99, 10767]})), \
             patch('routers.tracking.anime_is_visible', AsyncMock(return_value=False)):
            await self.client.get('/tracking/catalog', params={'q': 'Specific', 'region': 'DE'})
            curated = browse.await_args.kwargs
            await self.client.get('/tracking/catalog', params={'q': 'Specific', 'region': 'DE', 'broaden': 'true'})
            auto_broad = browse.await_args.kwargs
            await self.client.get('/tracking/catalog', params={'q': 'Specific', 'region': 'DE', 'unfiltered': 'true'})
            broad = browse.await_args.kwargs
        self.assertEqual((curated['min_runtime'], curated['excluded_genres'], curated['min_popularity']), (30, [99, 10767], 14))
        self.assertEqual((auto_broad['min_runtime'], auto_broad['excluded_genres'], auto_broad['min_popularity'], auto_broad['min_votes']), (30, [99, 10767], 0, 0))
        self.assertTrue(auto_broad['audience_curation'])
        self.assertEqual((broad['min_runtime'], broad['excluded_genres'], broad['min_popularity']), (0, [], 0))
        self.assertFalse(broad['audience_curation'])
        self.assertFalse(broad['show_anime'])
        self.assertEqual((broad['region'], broad['term'], broad['media_type']), ('DE', 'Specific', 'movie'))

    async def test_quick_search_scans_empty_curated_pages_before_deciding_no_matches(self):
        from core.browse_cursor import encode_search_cursor
        cursor = encode_search_cursor(2, -1, -1)
        with patch('core.browse.browse_page', AsyncMock(side_effect=[
            {'results': [], 'has_more': True, 'page': 1, 'source': 'remote', 'cursor': cursor},
            {'results': [{'title': 'Later curated hit'}], 'has_more': False, 'page': 2, 'source': 'remote'},
        ])) as browse:
            response = await self.client.get('/tracking/catalog', params={'q': 'Specific', 'scan_empty': 'true'})
        self.assertEqual(response.json()['results'], [{'title': 'Later curated hit'}])
        self.assertEqual(browse.await_count, 2)
        self.assertEqual(browse.await_args.kwargs['cursor'], (2, -1, -1))

    async def test_quick_empty_scanning_is_bounded_and_stops_on_degraded_results(self):
        for notice, expected in [(None, 6), ('Provider unavailable', 1)]:
            async def page(*args, **kwargs):
                return {'results': [], 'has_more': True, 'page': kwargs['page'], 'source': 'remote', 'notice': notice}
            with patch('core.browse.browse_page', AsyncMock(side_effect=page)) as browse:
                await self.client.get('/tracking/catalog', params={'q': 'Specific', 'scan_empty': 'true'})
            self.assertEqual(browse.await_count, expected)

    async def test_browse_score_validation_and_forwarding(self):
        for endpoint, target in [("browse", "core.browse.browse_page"), ("browse/sections", "core.browse.browse_sections")]:
            with patch(target, AsyncMock(return_value={"results": []})) as browse:
                for score in [0, 7.5, 10]:
                    response = await self.client.get(f"/tracking/{endpoint}", params={"min_score": score})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(browse.await_args.kwargs["min_score"], score)
                for value in [-1, 10.1, "invalid"]:
                    response = await self.client.get(f"/tracking/{endpoint}", params={"min_score": value})
                    self.assertEqual(response.status_code, 422)

    async def test_upcoming_preserves_screen_categories_without_audience_floors(self):
        from core.settings_store import ScreenDiscoverySettings

        for kind, categories in (('movie', [99, 10402, 10770]), ('series', [10763, 10764, 10767])):
            params = {'media_type': kind, 'status': 'upcoming', 'timeline': 'true', 'genres': '18'}
            for saved, unfiltered, expected in ((categories, False, categories), ([], False, []), (categories, True, [])):
                with self.subTest(kind=kind, saved=saved, unfiltered=unfiltered):
                    settings = ScreenDiscoverySettings(allow_guests=True, show_anime=True, country='US',
                        minimum_runtime=30, excluded_categories=saved, include_rereleases=False,
                        tmdb_key='fixture', mdblist_key=None)
                    with patch('core.settings_store.screen_discovery_settings', AsyncMock(return_value=settings)), \
                         patch('core.browse.browse_page', AsyncMock(return_value={'results': []})) as browse:
                        response = await self.client.get('/tracking/browse', params={**params, 'unfiltered': str(unfiltered)})
                    self.assertEqual(response.status_code, 200, response.text)
                    filters = browse.await_args.kwargs
                    self.assertEqual(filters['genres'], [18])
                    self.assertEqual(filters['excluded_genres'], expected)
                    self.assertEqual((filters['min_runtime'], filters['min_votes'], filters['min_popularity']), (0, 0, 0))

    async def test_show_all_quick_search_retains_low_vote_and_unknown_titles(self):
        with patch("core.tmdb.search_movies", AsyncMock(return_value={"results": [
            {"id": 1, "title": "Low vote title", "vote_count": 249},
            {"id": 2, "title": "Qualified title", "vote_count": 250},
            {"id": 3, "title": "Unknown vote title"},
        ]})):
            response = await self.client.get("/tracking/catalog", params={"q": "title", "unfiltered": "true"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({row["tmdb_id"] for row in response.json()["results"]}, {1, 2, 3})
        query = self.db.execute.await_args_list[0].args[0]
        self.assertNotIn(250, query.compile().params.values())
        self.assertNotIn("votes", response.text)

    async def test_quick_search_matches_original_titles_and_escapes_literal_wildcards(self):
        with patch('core.tmdb.search_movies', AsyncMock(return_value={'results': []})):
            response = await self.client.get('/tracking/catalog', params={'q': 'War_'})
        self.assertEqual(response.status_code, 200, response.text)
        query = next(call.args[0] for call in self.db.execute.await_args_list
                     if 'original_title' in str(getattr(call.args[0], 'whereclause', '')))
        self.assertIn('original_title', str(query.whereclause))
        self.assertIn('%War\\_%', query.compile().params.values())


@unittest.skipUnless(
    os.getenv("TRACKING_TEST_DATABASE_URL"), "Requires disposable PostgreSQL database"
)
class BrowseApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_ranked_continuation_failure_keeps_available_cards_and_retry_cursor(self):
        from core.mdblist_discovery import DiscoveryUnavailable

        for movie in self.movies[22:25]:
            movie.tmdb_data = {**movie.tmdb_data, 'vote_count': 3, 'popularity': 1}
        await self.db.commit()
        feed = [{'id': movie.tmdb_id, 'title': movie.title, 'imdb_votes': 100000} for movie in self.movies]
        async with self.discovery_settings(mdblist_key='fixture'):
            with patch('core.mdblist_discovery.ranked_rows', AsyncMock(side_effect=[
                    (feed, False), DiscoveryUnavailable('fixture outage'), (feed, False),
                 ])):
                path = '/tracking/browse'
                available = (await self.client.get(path)).raise_for_status().json()
                self.assertEqual([row['id'] for row in available['results']], [movie.id for movie in self.movies[:22]])
                self.assertTrue(available['has_more'])
                self.assertIn('temporarily unavailable', available['notice'])
                next_page = (await self.client.get(path, params={
                    'page': 2, 'source': 'remote', 'cursor': available['cursor'],
                })).raise_for_status().json()
                self.assertEqual([row['id'] for row in next_page['results']], [movie.id for movie in self.movies[25:49]])

    async def test_ranked_shelves_and_cursor_fill_past_authoritatively_rejected_ranks(self):
        for movie in self.movies[:24]:
            movie.tmdb_data = {**movie.tmdb_data, 'vote_count': 3, 'popularity': 1}
        await self.db.commit()
        feed = [{'id': movie.tmdb_id, 'title': movie.title, 'imdb_votes': 100000} for movie in self.movies]
        async with self.discovery_settings(mdblist_key='fixture'):
            with patch('core.mdblist_discovery.ranked_rows', AsyncMock(return_value=(feed, False))):
                shelves = (await self.client.get('/tracking/browse/sections')).raise_for_status().json()
                popular = next(section for section in shelves['sections'] if section['filters']['sort'] == 'popular')
                self.assertEqual([row['id'] for row in popular['results']], [movie.id for movie in self.movies[24:30]])
                path = '/tracking/browse'
                first = (await self.client.get(path)).raise_for_status().json()
                self.assertEqual([row['id'] for row in first['results']], [movie.id for movie in self.movies[24:48]])
                self.assertTrue(first['has_more'])
                next_page = (await self.client.get(path, params={
                    'page': 2, 'source': 'remote', 'cursor': first['cursor'],
                })).raise_for_status().json()
                self.assertEqual([row['id'] for row in next_page['results']], [movie.id for movie in self.movies[48:]])
                self.assertFalse(next_page['has_more'])

    async def test_search_cursor_preserves_local_and_provider_matches_without_catalogue_scan(self):
        feed=[{'id':900000+i,'title':f'Browse Public {i}','vote_count':500,'popularity':50} for i in range(70)]
        async def provider(query, page=1, **kwargs):
            return {'results':feed[(page-1)*20:page*20], 'total_pages':4}
        found=set();cursor=None
        async with self.discovery_settings(tmdb_key='fixture', mdblist_key='fixture'):
            with patch('core.mdblist_discovery.ranked_rows',AsyncMock(return_value=(feed,False))) as ranked, \
                 patch('core.tmdb.search_movies',AsyncMock(side_effect=provider)):
                for page in range(1,10):
                    params={'q':'Browse','page':page,'source':'remote'}
                    if cursor:params['cursor']=cursor
                    response=await self.client.get('/tracking/browse',params=params)
                    self.assertEqual(response.status_code,200,response.text)
                    data=response.json();self.assertLessEqual(len(data['results']),48)
                    found.update(row['tmdb_id'] for row in data['results'])
                    if not data['has_more']:break
                    cursor=data['cursor'];self.assertTrue(cursor)
                else:self.fail('Search pagination did not terminate')
        self.assertEqual(found,{movie.tmdb_id for movie in self.movies}|{row['id'] for row in feed})
        ranked.assert_not_awaited()

    async def test_invalid_search_cursor_is_a_validation_error(self):
        response=await self.client.get('/tracking/browse',params={'q':'a','cursor':'not-a-cursor'})
        self.assertEqual(response.status_code,422)

    async def test_prefix_exact_typo_and_future_titles_use_indexed_local_search(self):
        titles=[Media(title=title,media_type=MediaType.movie,release_date='2099-01-01',tmdb_data={'vote_count':500})
                for title in ('Dig','Digger','The Dig','Avengers: Doomsday')]
        self.db.add_all(titles);await self.db.commit()
        # An article-normalized exact match outranks a longer prefix.
        for term,expected in [('dig',['Dig','The Dig','Digger']),('doomsday',['Avengers: Doomsday'])]:
            response=await self.client.get('/tracking/browse',params={'q':term})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual([row['title'] for row in response.json()['results']],expected)
        response=await self.client.get('/tracking/browse',params={'q':'diggr'})
        self.assertIn('Digger',[row['title'] for row in response.json()['results']])

    async def test_airing_sql_and_detail_policy_agree(self):
        active=Media(title='Active release',media_type=MediaType.series,release_date='2020-01-01',status='Returning Series',
                     tmdb_data={'vote_count':1000,'status':'Returning Series',
                                'seasons':[{'season_number':1,'episode_count':8,'air_date':'2020-01-01'}],
                                'next_episode_to_air':{'season_number':1,'episode_number':5,'air_date':'2099-01-01'}})
        returning=Media(title='Between seasons',media_type=MediaType.series,release_date='2020-01-01',status='Returning Series',
                        tmdb_data={'vote_count':1000,'status':'Returning Series',
                                   'seasons':[{'season_number':2,'episode_count':8,'air_date':'2099-01-01'}]})
        self.db.add_all([active,returning]);await self.db.commit()
        for status,expected in [('airing',active.id),('returning',returning.id)]:
            response=await self.client.get('/tracking/browse',params={'status':status,'media_type':'series','sort':'title'})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual([row['id'] for row in response.json()['results']],[expected])
            if status == 'airing':
                self.assertEqual(response.json()['results'][0]['series_season'], {'number': 1, 'date': '2020-01-01'})

    async def test_series_shelves_and_grid_project_seasons_only_for_relevant_selections(self):
        series = Media(title='Fixture series', media_type=MediaType.series, release_date='2000-01-01',
                       status='Ended', imdb_rating=8, imdb_id='tt9900251', tmdb_rating=9,
                       tmdb_data={'popularity': 90, 'vote_count': 1000, 'status': 'Ended',
                                  'imdb': {'votes': 1000, 'popularity_rank': 1},
                                  'seasons': [{'season_number': 1, 'air_date': '2000-01-01'},
                                              {'season_number': 2, 'air_date': '2026-03-02', 'name': 'The Return'}]})
        self.db.add(series)
        await self.db.commit()
        expected = {'number': 2, 'name': 'The Return', 'date': '2026-03-02'}
        shelves = await self.client.get('/tracking/browse/sections', params={'media_type': 'series'})
        self.assertEqual(shelves.status_code, 200, shelves.text)
        sections = {section['filters']['sort']: section for section in shelves.json()['sections']}
        for sort in ('trending', 'newest'):
            self.assertTrue(sections[sort]['results'], sort)
            self.assertEqual(sections[sort]['results'][0]['series_season'], expected, sort)
        for sort in ('popular', 'score'):
            self.assertNotIn('series_season', sections[sort]['results'][0])
        popular = await self.client.get('/tracking/browse', params={'media_type': 'series', 'sort': 'popular'})
        self.assertEqual(popular.status_code, 200, popular.text)
        self.assertEqual(popular.json()['results'][0]['series_season'], expected)
        for params in ({'sort': 'oldest'}, {'sort': 'score'}, {'status': 'finished', 'sort': 'title'}):
            response = await self.client.get('/tracking/browse', params={'media_type': 'series', **params})
            self.assertEqual(response.status_code, 200, response.text)
            row, = response.json()['results']
            self.assertNotIn('series_season', row)
            self.assertEqual(row['release_date'], '2000-01-01')
        series.status = 'Canceled'
        series.tmdb_data = {**series.tmdb_data, 'status': 'Canceled'}
        await self.db.commit()
        response = await self.client.get('/tracking/browse', params={
            'media_type': 'series', 'status': 'cancelled', 'sort': 'newest', 'timeline': True,
        })
        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()['results'][0]
        self.assertEqual(row['series_title'], 'Fixture series')
        self.assertNotIn('series_season', row)

    async def test_runtime_and_categories_apply_before_paging_and_cached_shorts_cannot_reappear_remotely(self):
        from routers.profile import update_profile
        from schemas import UserProfileUpdate
        self.movies[0].runtime=2
        self.movies[1].runtime=30
        self.movies[2].tmdb_data={**self.movies[2].tmdb_data,'genres':[{'id':99,'name':'Documentary'}]}
        await self.db.flush()
        await update_profile(UserProfileUpdate(excluded_categories=[99,10764]),current_user=self.owner,db=self.db)
        pages=[(await self.client.get('/tracking/browse',params={'page':page})).json()['results'] for page in (1,2,3)]
        ids=[row['id'] for page in pages for row in page]
        self.assertEqual(len(ids),53)
        self.assertNotIn(self.movies[0].id,ids);self.assertNotIn(self.movies[2].id,ids)
        self.assertIn(self.movies[1].id,ids)
        async with self.discovery_settings(tmdb_key='fixture'):
            with patch('core.tmdb.search_movies',AsyncMock(return_value={'results':[{'id':self.movies[0].tmdb_id,'title':'Remote short','vote_count':500}],'total_pages':1})):
                for endpoint in ('catalog','browse'):
                    response=await self.client.get(f'/tracking/{endpoint}',params={'q':'Unmatched query'})
                    self.assertEqual(response.status_code,200,response.text)
                    self.assertEqual(response.json()['results'],[])
        await update_profile(UserProfileUpdate(minimum_movie_runtime=0,excluded_categories=[]),current_user=self.owner,db=self.db)
        self.assertEqual(len((await self.client.get('/tracking/catalog')).json()['results']),24)
        # Search retains the account setting. Curated Browse keeps its fixed runtime.
        all_rows = [(await self.client.get('/tracking/browse',params={'page':page})).json()['results']
                    for page in (1,2,3)]
        self.assertEqual(sum(map(len,all_rows)),54)
        query = await self.client.get('/tracking/browse', params={'q': self.movies[0].title})
        self.assertIn(self.movies[0].id, {row['id'] for row in query.json()['results']})

    async def test_exact_series_title_is_findable_in_catalog_and_browse(self):
        series = Media(title='War', media_type=MediaType.series, release_date='2026-10-01',
                       tmdb_data={'vote_count': 12, 'popularity': 5})
        near = Media(title='War Stories', media_type=MediaType.series, release_date='2026-10-01',
                     tmdb_data={'vote_count': 500})
        self.db.add_all([series, near])
        await self.db.flush()
        for endpoint in ('catalog', 'browse'):
            response = await self.client.get(f'/tracking/{endpoint}', params={'q': 'war', 'media_type': 'series'})
            self.assertEqual(response.status_code, 200, response.text)
            titles = [row['title'] for row in response.json()['results']]
            self.assertEqual(titles[0], 'War')
            self.assertIn('War Stories', titles)

        async def provider_search(query, page=1, **kwargs):
            return {'results': [
                {'id': 900001, 'name': 'War', 'vote_count': 12, 'popularity':5},
                {'id': 900002, 'name': 'War Stories', 'vote_count': 12, 'popularity':5},
            ], 'total_pages': 2}

        async with self.discovery_settings(tmdb_key='fixture'):
            with patch('core.tmdb.search_shows', AsyncMock(side_effect=provider_search)):
                for endpoint in ('catalog', 'browse'):
                    response = await self.client.get(f'/tracking/{endpoint}', params={'q': 'war', 'media_type': 'series'})
                    self.assertEqual(response.status_code, 200, response.text)
                    titles = [row['title'] for row in response.json()['results']]
                    self.assertEqual(titles[0], 'War')
                    self.assertIn('War Stories', titles)
                    self.assertIn(900001, {row['tmdb_id'] for row in response.json()['results']})
        response = await self.client.get(f'/tracking/title/{series.id}', params={'episodes': 'false'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['title'], 'War')

    async def test_votes_or_popularity_match_for_local_and_provider_titles_without_bypassing_other_filters(self):
        from routers.profile import update_profile
        from schemas import UserProfileUpdate
        await update_profile(UserProfileUpdate(minimum_movie_runtime=30,
                                             excluded_categories=[99]), current_user=self.owner, db=self.db)
        for kind in ('movie', 'series'):
            raw = []
            for index, (votes, popularity, genres, runtime) in enumerate([
                (10000, 2, [18], 150), (0, 14, [18], 150),
                (249, 13.9, [18], 150), (10000, 100, [99], 150),
                *(([(10000, 100, [18], 10)]) if kind == 'movie' else []),
            ]):
                row = {'id': 730000 + index, 'title': f'Threshold regression {index}',
                       'name': f'Threshold regression {index}', 'vote_count': votes, 'popularity': popularity,
                       'genre_ids': genres, 'runtime': runtime, 'release_date': '2020-01-01',
                       'first_air_date': '2020-01-01', 'adult': False}
                raw.append(row)
                self.db.add(Media(title=f'Threshold regression local {index}', media_type=MediaType(kind),
                    tmdb_id=720000 + index, runtime=runtime, release_date='2020-01-01', tmdb_data={**row,
                        'genres': [{'id': genre, 'name': 'Documentary' if genre == 99 else 'Drama'} for genre in genres]}))
            await self.db.flush()
            for key in (None, 'fixture'):
                async with self.discovery_settings(tmdb_key=key):
                    with patch('core.tmdb.search_movies' if kind == 'movie' else 'core.tmdb.search_shows',
                               AsyncMock(return_value={'results': raw, 'total_pages': 1})):
                        for endpoint in ('catalog', 'browse'):
                            response = await self.client.get('/tracking/' + endpoint,
                                params={'q': 'Threshold regression', 'media_type': kind, 'scan_empty': 'true'})
                            self.assertEqual(response.status_code, 200, response.text)
                            expected = {720000, 720001} | ({730000, 730001} if key else set())
                            self.assertEqual({row['tmdb_id'] for row in response.json()['results']}, expected,
                                             (kind, key, endpoint, response.text))

    async def asyncSetUp(self):
        self.engine = create_async_engine(os.environ["TRACKING_TEST_DATABASE_URL"])
        self.connection = await self.engine.connect()
        self.transaction = await self.connection.begin()
        self.db = AsyncSession(
            bind=self.connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        self.owner = User(
            username="browse-owner",
            email="browse-owner@example.test",
            api_key="browse-owner",
        )
        self.other = User(
            username="browse-other",
            email="browse-other@example.test",
            api_key="browse-other",
        )
        self.db.add_all([self.owner, self.other])
        await self.db.flush()
        self.movies = [
            Media(
                tmdb_id=400000 + i,
                title=f"Browse Film {i:02}",
                media_type=MediaType.movie,
                release_date="2021-02-03",
                imdb_id=f"tt{400000 + i}",
                imdb_rating=6 + i / 100,
                tmdb_rating=9 - i / 100,
                tmdb_data={
                    "genres": ["Drama", "Comedy"],
                    "vote_count": 500,
                    "popularity": i,
                    "imdb": {"votes": 1000 - i, "popularity_rank": i + 1},
                    "watch_providers": {
                        "US": {
                            "flatrate": [{"provider_id": 8, "provider_name": "Netflix"}]
                        }
                    },
                },
            )
            for i in range(55)
        ]
        self.db.add_all(self.movies)
        await self.db.flush()
        self.db.add_all(
            [
                TrackedEntry(
                    user_id=self.owner.id,
                    media_id=self.movies[0].id,
                    status="watching",
                    season_scores={},
                ),
                TrackedEntry(
                    user_id=self.other.id,
                    media_id=self.movies[1].id,
                    status="completed",
                    season_scores={},
                ),
            ]
        )
        self.global_settings = await self.db.get(GlobalSettings, 1)
        if self.global_settings is None:
            self.global_settings = GlobalSettings(id=1)
            self.db.add(self.global_settings)
        self.global_settings.enable_logged_out_navigation = True
        self.global_settings.show_anime = True
        self.global_settings.tmdb_api_key = None
        self.global_settings.mdblist_api_key = None
        await self.db.commit()
        self.viewer = self.owner
        app = FastAPI()
        app.include_router(router, prefix="/tracking")

        async def session():
            yield self.db

        app.dependency_overrides[get_db] = session
        app.dependency_overrides[get_optional_user] = lambda: self.viewer
        app.dependency_overrides[get_current_user_or_api_key] = lambda: self.viewer
        app.dependency_overrides[get_current_user] = lambda: self.viewer
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        from core.config import settings as config_settings
        self.env_tmdb_patch = patch.object(config_settings, "tmdb_api_key", None)
        self.env_tmdb_patch.start()
        self.runtime_patch = patch('core.tmdb.get_movie_light', AsyncMock(return_value={}))
        self.runtime_patch.start()
        self.chart_patch = patch("core.mdblist_discovery.cached_rows", return_value=[])
        self.chart_patch.start()

    @asynccontextmanager
    async def discovery_settings(self, *, tmdb_key=None, mdblist_key=None, show_anime=True, allow_guests=True):
        previous = (
            self.global_settings.tmdb_api_key,
            self.global_settings.mdblist_api_key,
            self.global_settings.show_anime,
            self.global_settings.enable_logged_out_navigation,
        )
        self.global_settings.tmdb_api_key = tmdb_key
        self.global_settings.mdblist_api_key = mdblist_key
        self.global_settings.show_anime = show_anime
        self.global_settings.enable_logged_out_navigation = allow_guests
        self.db.info.clear()
        await self.db.flush()
        try:
            yield
        finally:
            (
                self.global_settings.tmdb_api_key,
                self.global_settings.mdblist_api_key,
                self.global_settings.show_anime,
                self.global_settings.enable_logged_out_navigation,
            ) = previous
            self.db.info.clear()
            await self.db.flush()

    async def test_world_premiere_titles_are_blocked_from_preview_import_editor_and_detail(self):
        existing = Media(title='Special World Premiere', media_type=MediaType.movie, tmdb_id=987655, tmdb_data={'title': 'Special World Premiere'})
        self.db.add(existing)
        await self.db.flush()
        self.assertEqual((await self.client.get(f'/tracking/editor/{existing.id}')).status_code, 404)
        self.assertEqual((await self.client.get(f'/tracking/title/{existing.id}')).status_code, 404)

        wp = {'id': 987654, 'title': 'Avengers: Doomsday World Premiere', 'genres': [], 'adult': False}
        async with self.discovery_settings(tmdb_key='fixture'):
            with patch('core.tmdb.get_movie_light', AsyncMock(return_value=wp)):
                preview = await self.client.get('/tracking/catalog/movie/987654/preview')
            self.assertEqual(preview.status_code, 404, preview.text)
            # Commit the test savepoint before testing import rollback so shared setup rows remain intact.
            await self.db.commit()
            with patch('core.tmdb.get_movie', AsyncMock(return_value=wp)):
                imported = await self.client.post('/tracking/catalog/movie/987654')
            self.assertEqual(imported.status_code, 404, imported.text)
            from sqlalchemy import select
            persisted = (await self.db.execute(select(Media).where(Media.tmdb_id == 987654))).scalar_one_or_none()
            self.assertIsNone(persisted)

    async def asyncTearDown(self):
        self.env_tmdb_patch.stop()
        self.runtime_patch.stop()
        self.chart_patch.stop()
        await self.client.aclose()
        await self.db.close()
        await self.transaction.rollback()
        await self.connection.close()
        await self.engine.dispose()

    async def test_cinema_local_filter_intersects_genres_streaming_and_pagination(self):
        for index,movie in enumerate(self.movies):
            movie.tmdb_data={**movie.tmdb_data,'theatrical_release_dates':
                ['2099-01-01'] if index==0 else ['2020-01-01'] if index%2==0 else []}
        await self.db.flush()
        first=await self.client.get('/tracking/browse?cinema=1&genres=18&provider=8&sort=popular')
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual([r['id'] for r in first.json()['results']],[m.id for m in self.movies[2::2]][:24])
        self.assertTrue(first.json()['has_more'])
        second=await self.client.get('/tracking/browse?cinema=1&genres=18&provider=8&sort=popular&source=local&page=2')
        self.assertEqual([r['id'] for r in second.json()['results']],[m.id for m in self.movies[2::2]][24:])
        self.assertFalse(second.json()['has_more'])

    async def test_cinema_uses_account_country_in_grid_timeline_and_paging(self):
        profile=UserProfileData(user_id=self.viewer.id,country='DE')
        self.db.add(profile)
        for index,movie in enumerate(self.movies):
            movie.tmdb_data={**movie.tmdb_data,'popularity':80,'theatrical_release_dates':['2020-01-01'],
                'theatrical_release_dates_by_country':{'US':['2020-01-01'],'DE':
                    ['2099-01-01'] if index==0 else ['2020-01-01'] if index%2==0 else []}}
        await self.db.flush()
        expected=[m.id for m in self.movies[2::2]]
        for sort in ('popular','newest'):
            found=[]; cursor=None
            for page in (1,2):
                params={'cinema':1,'sort':sort,'page':page,'source':'local'}
                if cursor:params['cursor']=cursor
                response=await self.client.get('/tracking/browse',params=params)
                self.assertEqual(response.status_code,200,response.text)
                cursor=response.json().get('cursor')
                found.extend(row['id'] for row in response.json()['results'])
            self.assertEqual(set(found),set(expected))
        profile.country=None;await self.db.flush()
        response=await self.client.get('/tracking/browse?cinema=1&source=local&sort=popular')
        self.assertEqual(len(response.json()['results']),24)
        self.assertIn(self.movies[0].id,[row['id'] for row in response.json()['results']])

    async def test_account_country_save_preserves_other_profile_settings(self):
        from routers.profile import update_profile,account_countries
        from schemas import UserProfileUpdate
        profile=UserProfileData(user_id=self.viewer.id,country='US',bio='Preserved biography',profile_color='#ff5599',apply_site_wide=True)
        self.db.add(profile);await self.db.flush()
        updated=await update_profile(UserProfileUpdate(country='de'),current_user=self.viewer,db=self.db)
        self.assertEqual(updated.country,'DE');self.assertEqual(updated.bio,'Preserved biography')
        self.assertEqual(updated.profile_color,'#ff5599');self.assertTrue(updated.apply_site_wide)
        options=await account_countries(self.viewer)
        self.assertIn({'code':'DE','name':'Germany'},options)
        updated=await update_profile(UserProfileUpdate(country=None),current_user=self.viewer,db=self.db)
        self.assertIsNone(updated.country)

    async def test_category_previews_match_view_all_and_keep_viewer_state_private(self):
        for movie in self.movies:
            movie.tmdb_data = {**movie.tmdb_data,'popularity':80}
        self.movies[2].release_date = date.today().isoformat()
        self.movies[3].release_date = (date.today() + timedelta(days=365)).isoformat()
        self.movies[3].imdb_rating = 10
        await self.db.flush()
        response = await self.client.get("/tracking/browse/sections")
        self.assertEqual(response.status_code, 200, response.text)
        sections = response.json()["sections"]
        self.assertEqual(len(sections), 4)
        self.assertEqual(sections[0]["filters"], {"sort": "trending", "min_score": "0"})
        for section in sections:
            full = (
                await self.client.get("/tracking/browse", params=section["filters"])
            ).json()
            self.assertEqual(
                [row["id"] for row in section["results"]],
                [row["id"] for row in full["results"][:6]],
            )
            for row in section["results"]:
                if row["id"] == self.movies[0].id:
                    self.assertEqual(row["list_status"], "watching")
                if row["id"] == self.movies[1].id:
                    self.assertIsNone(row["list_status"])
        self.assertEqual(sections[1]['results'][0]['id'], self.movies[2].id)
        newest_dates = [row['release_date'] for row in sections[1]['results']]
        self.assertEqual(newest_dates, sorted(newest_dates, reverse=True))
        self.assertNotIn(self.movies[3].id, [row["id"] for row in sections[1]["results"]])
        self.assertIn(self.movies[3].id, [row["id"] for row in sections[-1]["results"]])
        self.viewer = None
        anonymous = (await self.client.get("/tracking/browse/sections")).json()
        self.assertTrue(
            all(
                row["list_status"] is None
                for section in anonymous["sections"]
                for row in section["results"]
            )
        )

    async def test_highest_rated_uses_imdb_not_tmdb_and_excludes_missing_scores(self):
        self.movies[-1].imdb_rating = None
        await self.db.flush()
        response = await self.client.get("/tracking/browse", params={"sort": "score"})
        rows = response.json()["results"]
        self.assertEqual(rows[0]["id"], self.movies[-2].id)
        self.assertNotIn(self.movies[-1].id, [row["id"] for row in rows])
        self.assertNotEqual(rows[0]["id"], self.movies[0].id)

    async def test_popularity_and_trending_ignore_tmdb_order(self):
        for sort in ("popular", "trending"):
            rows = (
                await self.client.get("/tracking/browse", params={"sort": sort})
            ).json()["results"]
            self.assertEqual(rows[0]["id"], self.movies[0].id)
            self.assertEqual(rows[1]["id"], self.movies[1].id)

    async def test_cached_chart_supplies_missing_local_imdb_rating_and_rank(self):
        self.movies[0].imdb_rating = None
        self.movies[1].imdb_rating = None
        await self.db.flush()
        rows = [
            {
                "imdb_id": self.movies[1].imdb_id,
                "rating": 9.9,
                "votes": 10000,
                "rank": 1,
            },
            {
                "imdb_id": self.movies[0].imdb_id,
                "rating": None,
                "votes": 100,
                "rank": 2,
            },
        ]
        with patch("core.mdblist_discovery.cached_rows", return_value=rows):
            for sort in ("score", "trending", "popular"):
                result = (
                    await self.client.get("/tracking/browse", params={"sort": sort})
                ).json()
                self.assertEqual(result["results"][0]["id"], self.movies[1].id)
        with patch("core.mdblist_discovery.cached_rows", return_value=[rows[1]]):
            response = await self.client.get(
                "/tracking/browse", params={"sort": "score"}
            )
            self.assertEqual(response.status_code, 200, response.text)

    async def test_local_pagination_has_no_duplicates_and_ends(self):
        pages = [
            (
                await self.client.get(
                    "/tracking/browse", params={"source": "local", "page": page}
                )
            ).json()
            for page in (1, 2, 3)
        ]
        self.assertEqual([len(p["results"]) for p in pages], [24, 24, 7])
        self.assertEqual([p["has_more"] for p in pages], [True, True, False])
        self.assertEqual(len({r["id"] for p in pages for r in p["results"]}), 55)
        self.assertEqual(pages[0]["results"][0]["list_status"], "watching")
        self.assertIsNone(pages[0]["results"][1]["list_status"])

    async def test_broad_cached_feed_stays_below_database_parameter_limit(self):
        rows = [{"imdb_id": f"tt{i}", "rating": 8, "votes": i, "rank": i}
                for i in range(1, 10001)]
        rows.append({"imdb_id": self.movies[0].imdb_id, "rating": 10,
                     "votes": 1000000, "rank": 1})
        with patch("core.mdblist_discovery.cached_rows", return_value=rows):
            response = await self.client.get("/tracking/browse", params={"sort": "score"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["results"][0]["id"], self.movies[0].id)

    async def test_mdblist_browse_works_without_tmdb_and_retains_private_viewer_state(self):
        item = {"id": self.movies[0].tmdb_id, "type": "movie", "title": "MDBList title",
                "imdb_id": self.movies[0].imdb_id, "imdb_score": 9.3, "imdb_votes": 100000,
                "genre_ids": [18], "release_date": "2021-02-03"}
        async with self.discovery_settings(mdblist_key="mdb"):
            with patch(
                "core.mdblist_discovery.ranked_rows", AsyncMock(return_value=([item], False))
            ), patch("core.tmdb.find_by_external_id", AsyncMock()) as resolve:
                response = await self.client.get("/tracking/browse", params={"sort": "score"})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["source"], "remote")
        self.assertFalse(result["has_more"])
        self.assertEqual(result["results"][0]["imdb_score"], 9.3)
        self.assertEqual(result["results"][0]["list_status"], "watching")
        resolve.assert_not_awaited()

    async def test_combined_local_filters_and_regional_streaming(self):
        filters = {
            "genres": "18,35",
            "start": "2020-01-01",
            "end": "2022-01-01",
            "status": "released",
            "provider": 8,
            "region": "US",
        }
        response = await self.client.get("/tracking/browse", params=filters)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["results"]), 24)
        response = await self.client.get(
            "/tracking/browse", params={**filters, "region": "DE"}
        )
        self.assertEqual(response.json()["results"], [])
        response = await self.client.get(
            "/tracking/browse", params={**filters, "genres": "18,80"}
        )
        self.assertEqual(response.json()["results"], [])

    async def test_fuzzy_search_and_literal_wildcards(self):
        response = await self.client.get(
            "/tracking/browse", params={"q": "Browze Flm 00"}
        )
        self.assertTrue(response.json()["results"])
        response = await self.client.get("/tracking/browse", params={"q": "%"})
        self.assertEqual(response.json()["results"], [])

    async def test_local_facets_retain_stored_services(self):
        response = await self.client.get("/tracking/browse/facets")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn({"id": 8, "name": "Netflix"}, response.json()["providers"])

    async def test_editor_snapshots_include_complete_viewer_fields_without_provider_calls(self):
        from sqlalchemy import select
        entry = (await self.db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == self.owner.id,
            TrackedEntry.media_id == self.movies[0].id,
        ))).scalar_one()
        entry.notes = "Viewer notes"
        entry.favorite = True
        entry.manual_score = 8.5
        entry.start_date = date(2021, 2, 3)
        entry.rewatch_count = 2
        self.movies[0].backdrop_path = "/background.jpg"
        await self.db.commit()
        with patch("core.external_scores.refresh_external_scores", AsyncMock()) as refresh:
            response = await self.client.get(f"/tracking/editor/{self.movies[0].id}")
        self.assertEqual(response.status_code, 200, response.text)
        refresh.assert_not_awaited()
        row = response.json()
        self.assertEqual(row["entry"]["notes"], "Viewer notes")
        self.assertEqual(row["entry"]["manual_score"], 8.5)
        self.assertTrue(row["entry"]["favorite"])
        self.assertEqual(row["entry"]["start_date"], "2021-02-03")
        self.assertEqual(row["entry"]["rewatch_count"], 2)
        self.assertEqual(row["backdrop"], f"https://images.metahub.space/background/high/{self.movies[0].imdb_id}/img")
        self.assertFalse(row["editor_library"]["available"])
        self.viewer = self.other
        response = await self.client.get(f"/tracking/editor/{self.movies[0].id}")
        self.assertIsNone(response.json()["entry"])
        self.assertNotIn("Viewer notes", response.text)

    async def test_browse_and_search_seed_private_editor_snapshots_for_known_and_new_titles(self):
        response = await self.client.get("/tracking/browse", params={"sort": "oldest"})
        rows = response.json()["results"]
        own = next(row for row in rows if row["id"] == self.movies[0].id)
        other = next(row for row in rows if row["id"] == self.movies[1].id)
        self.assertEqual(own["entry"]["status"], "watching")
        self.assertIn("notes", own["entry"])
        self.assertIsNone(other["entry"])
        async with self.discovery_settings(tmdb_key="key"):
            with patch("core.tmdb.search_movies", AsyncMock(return_value={"results":[
                {"id":400000,"title":"Known remote","vote_count":250},
                {"id":999999,"title":"New remote","vote_count":250},
            ]})):
                response = await self.client.get("/tracking/catalog", params={"q":"Remote"})
        rows = response.json()["results"]
        known = next(row for row in rows if row["tmdb_id"] == 400000)
        new = next(row for row in rows if row["tmdb_id"] == 999999)
        self.assertEqual(known["id"], self.movies[0].id)
        self.assertEqual(known["entry"]["status"], "watching")
        self.assertIsNone(new["id"])
        self.assertIsNone(new["entry"])
        self.viewer = None
        response = await self.client.get("/tracking/browse")
        self.assertTrue(all("entry" not in row for row in response.json()["results"]))

    async def test_editor_library_snapshot_respects_private_intents_and_avoids_credentials(self):
        from models import MediaServerConnection
        from models.streaming_library import StreamingLibraryIntent
        self.db.add_all([
            MediaServerConnection(user_id=self.owner.id, type="stremio", name="Stream",
                                  url="https://example.test", token="private-token"),
            StreamingLibraryIntent(user_id=self.owner.id, media_id=self.movies[0].id, desired=True),
            StreamingLibraryIntent(user_id=self.other.id, media_id=self.movies[1].id, desired=True),
        ])
        await self.db.commit()
        response = await self.client.get("/tracking/browse", params={"sort":"oldest"})
        rows = response.json()["results"]
        own = next(row for row in rows if row["id"] == self.movies[0].id)
        other = next(row for row in rows if row["id"] == self.movies[1].id)
        self.assertEqual(own["editor_library"], {"available":True, "desired":True})
        self.assertEqual(other["editor_library"], {"available":True, "desired":False})
        self.assertNotIn("private-token", response.text)
        self.viewer = self.other
        response = await self.client.get(f"/tracking/editor/{self.movies[1].id}")
        self.assertEqual(response.json()["editor_library"], {"available":False, "desired":False})

    async def test_remote_cards_resolve_local_ids_and_viewer_state(self):
        async with self.discovery_settings(tmdb_key="key", mdblist_key="mdb"):
            with patch(
                "core.browse.remote_page",
                AsyncMock(
                    return_value=(
                        {"total_pages": 2},
                        [
                            {
                                "id": 400000,
                                "title": "Remote name",
                                "genre_ids": [18],
                                "release_date": "2021-02-03",
                            }
                        ],
                    )
                ),
            ):
                response = await self.client.get("/tracking/browse")
        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()["results"][0]
        self.assertEqual(row["id"], self.movies[0].id)
        self.assertEqual(row["list_status"], "watching")
        self.assertEqual(row['release_date'], '2021-02-03')
        self.assertTrue(response.json()["has_more"])

    async def test_remote_failure_does_not_change_sources_mid_scroll(self):
        async with self.discovery_settings(tmdb_key="key", mdblist_key="mdb"):
            with patch("core.browse.remote_page", AsyncMock(side_effect=OSError("offline"))):
                first = await self.client.get("/tracking/browse")
                second = await self.client.get(
                    "/tracking/browse", params={"page": 2, "source": "remote"}
                )
        self.assertEqual(first.json()["source"], "local")
        self.assertEqual(second.status_code, 502)

    async def test_viewport_reuses_editor_context_and_retains_later_exact_matches(self):
        from core import tracking_editor

        pages = {
            1: [{'id': 400000, 'title': 'A rare signal story'}],
            2: [],
            3: [{'id': 880003, 'title': 'Rare Signal', 'popularity': 100}],
            4: [{'id': 400000, 'title': 'A rare signal sequel'}],
            5: [],
            6: [],
            7: [{'id': 880007, 'title': 'Rare Signal: Return'}],
        }

        async def remote(term, kind, key, filters, page, **kwargs):
            return {'page': page, 'has_more': page < 7, 'provider_more': page < 7}, pages[page]

        params = dict(q='Rare Signal', unfiltered='true')
        with (patch('core.settings_store.get_server_tmdb_key', return_value='key'),
              patch('core.browse.remote_page', side_effect=remote) as fetch,
              patch.object(tracking_editor, 'attach_editor_context', wraps=tracking_editor.attach_editor_context) as editor):
            response = await self.client.get('/tracking/browse', params={**params, 'window_target': 24})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(fetch.await_count, 6)
            editor.assert_awaited_once()
            window = response.json()
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            self.assertEqual([row['tmdb_id'] for row in window['results']], [880003, 400000])
            self.assertEqual(window['results'][1]['title'], 'A rare signal sequel')
            self.assertEqual(window['results'][1]['list_status'], 'watching')
            self.assertEqual(window['page'], 6)
            more = (await self.client.get('/tracking/browse', params={
                **params, 'page': 7, 'source': window['source'], 'cursor': window['cursor'],
            })).raise_for_status().json()
            self.assertEqual([row['tmdb_id'] for row in more['results']], [880007])
            fetch.reset_mock()
            fetch.side_effect = [({'page': 1, 'has_more': True, 'provider_more': True}, pages[1]),
                                 OSError('later page failed')]
            partial = (await self.client.get('/tracking/browse', params={**params, 'window_target': 24})).raise_for_status().json()
            self.assertTrue(partial['window_incomplete'])
            self.assertTrue(partial['has_more'])
            self.assertEqual(partial['page'], 1)
            self.assertEqual(partial['results'][0]['list_status'], 'watching')

    async def test_viewport_stops_admitting_pages_after_disconnect(self):
        from core.browse import browse_window

        with patch('core.browse.browse_page', AsyncMock(return_value={
            'results': [], 'page': 1, 'has_more': True, 'source': 'remote', 'cursor': 'unused',
        })) as fetch:
            self.assertIsNone(await browse_window(self.db, self.viewer, target=24,
                                                disconnected=AsyncMock(side_effect=[False, True]), term='sparse'))
            fetch.assert_awaited_once()

    async def test_chronological_stream_does_not_switch_to_local_when_key_is_removed(self):
        for sort in ('newest','upcoming'):
            response=await self.client.get('/tracking/browse',params={'sort':sort,'source':'remote','page':2})
            self.assertEqual(response.status_code,502,response.text)

    async def test_public_search_metadata_cannot_bypass_known_adult_or_admin_anime_exclusions(self):
        self.movies[0].adult=True
        self.movies[1].tmdb_data={**self.movies[1].tmdb_data,'genres':['Animation'], 'original_language':'ja','origin_country':['JP']}
        self.movies[2].tmdb_data={**self.movies[2].tmdb_data,'genres':['Documentary']}
        await self.db.flush()
        raw=[{'id':movie.tmdb_id,'title':'Public search match','adult':False,'genre_ids':[], 'popularity':80} for movie in self.movies[:3]]
        async with self.discovery_settings(tmdb_key='fixture', show_anime=False):
            with patch('core.tmdb.search_movies',AsyncMock(return_value={'results':raw,'total_pages':1})):
                for endpoint in ('catalog','browse'):
                    response=await self.client.get('/tracking/'+endpoint,params={'q':'Public search match'})
                    self.assertEqual(response.status_code,200,response.text)
                    self.assertEqual(response.json()['results'],[])
                broad=await self.client.get('/tracking/browse',params={'q':'Public search match','unfiltered':'true'})
                self.assertEqual([row['id'] for row in broad.json()['results']],[self.movies[2].id])

    async def test_retired_threshold_settings_are_not_exposed(self):
        response = await self.client.get('/tracking/preferences')
        self.assertNotIn('minimum_popularity', response.json())
        from schemas import UserProfileResponse, UserProfileUpdate
        self.assertNotIn('minimum_votes', UserProfileResponse.model_fields)
        self.assertNotIn('minimum_votes', UserProfileUpdate.model_fields)

    async def test_search_runtime_and_categories_are_bypassed_only_by_show_all(self):
        from routers.profile import update_profile
        from schemas import UserProfileUpdate
        await update_profile(UserProfileUpdate(minimum_movie_runtime=45, excluded_categories=[99]),
                             current_user=self.owner, db=self.db)
        raw = [{'id': 987001, 'title': 'Policy match short', 'popularity': 80, 'vote_count':500, 'genre_ids': [18]},
               {'id': 987002, 'title': 'Policy match documentary', 'popularity': 80, 'vote_count':500, 'genre_ids': [99]},
               {'id': 987003, 'title': 'Policy match feature', 'popularity': 80, 'vote_count':500, 'genre_ids': [18]}]
        async def runtime(identifier, **kwargs):
            return {'runtime': 12 if identifier == 987001 else 100}
        async with self.discovery_settings(tmdb_key='fixture'):
            with patch('core.tmdb.search_movies', AsyncMock(return_value={'results': raw, 'total_pages': 1})), \
                 patch('core.tmdb.get_movie_light', AsyncMock(side_effect=runtime)) as read:
                for endpoint in ('catalog', 'browse'):
                    response = await self.client.get('/tracking/' + endpoint, params={'q': 'Policy match'})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual([row['tmdb_id'] for row in response.json()['results']], [987003])
                self.assertNotIn(987002, [call.args[0] for call in read.await_args_list])
                read.reset_mock()
                broad = await self.client.get('/tracking/browse', params={'q': 'Policy match', 'unfiltered': 'true'})
                self.assertEqual({row['tmdb_id'] for row in broad.json()['results']}, {987001, 987002, 987003})
                read.assert_not_awaited()

    async def test_text_query_in_upcoming_finds_a_dated_return_instead_of_testing_the_original_premiere(self):
        from core.chronological_discovery import _cache
        _cache._store.clear()
        raw={'id':990011,'name':'Silo','first_air_date':'2020-01-01','popularity':80,'vote_count':500,
             'genre_ids':[18], 'networks':[{'origin_country':'US'}]}
        cached=Media(title='Silo',media_type=MediaType.series,tmdb_id=990011,release_date='2020-01-01',
            tmdb_data={**raw,'seasons':[{'season_number':2,'air_date':'2098'}]})
        self.db.add(cached);await self.db.flush()
        detail={**raw,'seasons':[{'season_number':2,'air_date':'2099-02','name':'The Return'}]}
        async with self.discovery_settings(tmdb_key='fixture'):
            with patch('core.tmdb.search_shows',AsyncMock(return_value={'results':[raw],'total_pages':1})) as search, \
                 patch('core.tmdb._get',AsyncMock(return_value=detail)) as metadata:
                for timeline in (False,True):
                    response=await self.client.get('/tracking/browse',params={'q':'Silo','media_type':'series',
                        'sort':'upcoming','timeline':str(timeline).lower(),'genres':'18'})
                    self.assertEqual(response.status_code,200,response.text)
                    rows=response.json()['results']
                    self.assertEqual([(row['title'],row['release_date']) for row in rows],[('Silo · Season 2','2099-02')])
                    self.assertEqual(rows[0]['series_title'], 'Silo')
                    self.assertEqual(rows[0]['series_season'], {'number': 2, 'name': 'The Return', 'date': '2099-02'})
                response=await self.client.get('/tracking/browse',params={'q':'Silo','media_type':'series',
                    'sort':'upcoming','timeline':'true','include_returning':'false'})
                self.assertEqual(response.json()['results'],[])
        self.assertEqual(search.await_count, 1)  # One raw search feeds both return policies.
        self.assertEqual(metadata.await_count,2)

    async def test_invalid_filters_are_rejected(self):
        for filters in [
            {"genres": "123456"},
            {"start": "2022-01-01", "end": "2020-01-01"},
            {"status": "airing"},
            {"page": 0},
            {"region": "../US"},
        ]:
            response = await self.client.get("/tracking/browse", params=filters)
            self.assertEqual(response.status_code, 422, response.text)

    async def test_upcoming_requires_local_release_evidence_instead_of_attention(self):
        from core.show_metadata import apply_show_metadata
        from models import Show

        release = '2099-01-03'
        local_movie = Media(title='Regional test film', media_type=MediaType.movie, tmdb_id=700301,
            release_date=release, runtime=15, tmdb_data={'vote_count': 0, 'popularity': 1,
                'theatrical_release_dates_by_country': {'DE': [release]}})
        worldwide_movie = Media(title='Worldwide test film', media_type=MediaType.movie, tmdb_id=700302,
            release_date=release, tmdb_data={'vote_count': 900, 'popularity': 135})
        local_series = Media(title='Regional test series', media_type=MediaType.series, tmdb_id=700303,
            release_date='2020-01-01', tmdb_data={'seasons': [{'season_number': 2, 'air_date': release}]})
        show = Show(title=local_series.title, tmdb_id=local_series.tmdb_id)
        apply_show_metadata(show, {'watch/providers': {'results': {'DE': {'flatrate': [{'provider_id': 8}]}}}})
        worldwide_series = Media(title='Worldwide test series', media_type=MediaType.series, tmdb_id=700304,
            release_date=release, tmdb_data={'popularity': 135})
        self.db.add_all([local_movie, worldwide_movie, local_series, worldwide_series, show])
        await self.db.flush()
        for kind, local, worldwide in (('movie', local_movie, worldwide_movie),
                                        ('series', local_series, worldwide_series)):
            params = {'media_type': kind, 'sort': 'upcoming', 'source': 'local', 'region': 'DE'}
            response = await self.client.get('/tracking/browse', params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual({row['id'] for row in response.json()['results']}, {local.id})
            response = await self.client.get('/tracking/browse', params={**params, 'unfiltered': 'true'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual({row['id'] for row in response.json()['results']}, {local.id, worldwide.id})
            response = await self.client.get('/tracking/browse', params={**params, 'q': worldwide.title})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn(worldwide.id, [row['id'] for row in response.json()['results']])
        response = await self.client.get('/tracking/browse', params={
            'media_type': 'series', 'sort': 'upcoming', 'source': 'local', 'region': 'US',
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(local_series.id, [row['id'] for row in response.json()['results']])

    async def test_wrestling_programs_are_hidden_in_browse_but_searchable(self):
        events = {'popularity': 90, 'vote_count': 500, 'first_air_date': '2019-10-02',
                  'networks': [{'origin_country': 'US'}],
                  'seasons': [{'season_number': 9, 'air_date': '2099-01-02'}]}
        dynamite = Media(title='All Elite Wrestling: Dynamite', tmdb_id=91555,
                        media_type=MediaType.series, release_date='2019-10-02', tmdb_data=events)
        scripted = Media(title='The Wrestler', tmdb_id=12093, media_type=MediaType.movie,
                         release_date='2008-09-07', tmdb_data={'vote_count': 500})
        self.db.add_all([dynamite, scripted])
        await self.db.flush()
        for unfiltered in ('false', 'true'):
            params = {'media_type': 'series', 'sort': 'upcoming', 'source': 'local', 'unfiltered': unfiltered}
            response = await self.client.get('/tracking/browse', params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(any(row['id'] == dynamite.id for row in response.json()['results']))
            response = await self.client.get('/tracking/browse', params={**params, 'q': dynamite.title})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn(dynamite.id, [row['id'] for row in response.json()['results']])
        response = await self.client.get('/tracking/browse', params={
            'source': 'local', 'sort': 'title', 'start': '2008-01-01', 'end': '2008-12-31',
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(scripted.id, [row['id'] for row in response.json()['results']])

    async def test_cached_upcoming_events_page_beyond_500_titles_without_loading_catalogue(self):
        from datetime import timedelta
        titles = [Media(title=f'Return {i:04}', media_type=MediaType.series, tmdb_id=700000+i,
            release_date='2020-01-01', tmdb_data={'popularity':80, 'vote_count':500, 'first_air_date':'2020-01-01',
                'networks': [{'origin_country': 'US'}], 'seasons':[{'season_number':2,'air_date':(date(2090,1,1)+timedelta(days=i)).isoformat()}]})
            for i in range(505)]
        self.db.add_all(titles);await self.db.flush()
        found=[]; cursor=None
        for number in range(1,25):
            params={'media_type':'series','sort':'upcoming','source':'local','page':number}
            if cursor:params['cursor']=cursor
            response=await self.client.get('/tracking/browse',params=params)
            self.assertEqual(response.status_code,200,response.text)
            data=response.json();found.extend(data['results'])
            if not data['has_more']:break
            cursor=data['cursor'];self.assertTrue(cursor)
        self.assertEqual(len(found),505)
        self.assertEqual(len({row['release_event'] for row in found}),505)
        self.assertEqual([row['release_date'] for row in found],sorted(row['release_date'] for row in found))

    async def test_provider_and_cached_partial_seasons_share_one_ordered_paged_stream(self):
        from core.browse_cursor import decode_search_cursor
        shows=[Media(title=f'Cached {i}',media_type=MediaType.series,tmdb_id=800000+i,
            release_date='2020-01-01',tmdb_data={'popularity':80,'first_air_date':'2020-01-01',
                'networks': [{'origin_country': FILTERS['region']}],
                'seasons':[{'season_number':2,'year':2090+i}]}) for i in range(31)]
        self.db.add_all(shows);await self.db.flush()
        provider=[{'id':900000+i,'title':f'Provider {i}','release_date':f'{2090+i}-06-01',
            'release_event':f'series:{900000+i}:season:2','release_season':2,'popularity':80} for i in range(35)]
        async def remote(kind,key,filters,*,offset=0,**kwargs):
            batch=provider[offset:offset+24]
            return {'window_lower':None,'window_upper':None,'window_has_more':offset+len(batch)<len(provider),
                    'more_windows':False,'partial':False,'notice':None},batch
        cursor=None;found=[]
        with patch('core.chronological_discovery.page',AsyncMock(side_effect=remote)):
            for number in range(1,8):
                from core.browse import browse_page
                data=await browse_page(self.db,self.viewer,term='',media_type='series',page=number,
                    source='remote',show_anime=True,key='fixture',cursor=decode_search_cursor(cursor),
                    **{**FILTERS,'sort':'upcoming','min_popularity':25})
                found.extend(data['results'])
                if not data['has_more']:break
                cursor=data['cursor']
        self.assertEqual(len(found),66)
        self.assertEqual(len({row['release_event'] for row in found}),66)
        from core.release_events import window
        order=[window(row['release_date'])[0] for row in found]
        self.assertEqual(order,sorted(order))
        self.assertTrue(any(row['release_date']=='2090' for row in found))

    async def test_movie_timeline_prefers_fresh_country_date_over_cached_worldwide_premiere(self):
        from core.release_browse import page
        from core.release_events import events
        fresh_date = (date.today() - timedelta(days=2)).isoformat()
        cached_date = (date.today() - timedelta(days=1)).isoformat()
        raw = {'id': 1561726, 'title': 'Masterplan', 'popularity': 80, 'release_date': cached_date}
        movie = Media(title='Masterplan', media_type=MediaType.movie, tmdb_id=raw['id'],
            release_date=cached_date, tmdb_data=raw)
        self.db.add(movie)
        await self.db.flush()
        fresh = {**raw, 'release_date': fresh_date, 'release_dates': {'results': [
            {'iso_3166_1': 'DE', 'release_dates': [{'type': 4, 'release_date': fresh_date}]}]}}
        provider = events(fresh, 'movie', country='DE')
        remote = {'window_lower': (date.today() - timedelta(days=10)).isoformat(),
            'window_upper': date.today().isoformat(), 'window_has_more': False,
            'more_windows': False, 'partial': False, 'notice': None,
            'event_keys': [row['release_event'] for row in provider]}
        data = await page(self.db, self.viewer, media_type='movie',
            filters={**FILTERS, 'sort': 'newest', 'region': 'DE'}, key='fixture',
            show_anime=True, page_number=1, prefetched=(remote, provider))
        matches = [row for row in data['results'] if row['tmdb_id'] == raw['id']]
        self.assertEqual([(row['id'], row['release_date']) for row in matches], [(movie.id, fresh_date)])

    async def test_movie_timeline_does_not_repeat_consumed_provider_premiere_on_later_local_page(self):
        from core.browse_cursor import decode_search_cursor
        from core.release_browse import page
        from core.release_events import events
        day = lambda days: (date.today() - timedelta(days=days)).isoformat()
        cached = Media(title='Masterplan', media_type=MediaType.movie, tmdb_id=1561726,
            release_date=day(4), tmdb_data={'popularity': 80})
        local = Media(title='Local only', media_type=MediaType.movie, tmdb_id=990100,
            release_date=day(2), tmdb_data={'popularity': 80})
        self.db.add_all([cached, local])
        await self.db.flush()
        provider = [events({'id': native, 'title': title, 'release_date': day(days), 'popularity': 80},
            'movie', country='DE')[0] for native, title, days in ((1561726, 'Masterplan', 1), (990101, 'Remote only', 3))]
        async def remote(kind, key, filters, *, offset=0, **kwargs):
            batch = provider[offset:offset + 1]
            return {'window_lower': day(10), 'window_upper': day(0),
                'window_has_more': offset + len(batch) < len(provider), 'more_windows': False,
                'partial': False, 'notice': None, 'event_keys': [row['release_event'] for row in provider]}, batch
        found, cursor = [], None
        with patch('core.chronological_discovery.page', AsyncMock(side_effect=remote)):
            for number in range(1, 8):
                data = await page(self.db, self.viewer, media_type='movie',
                    filters={**FILTERS, 'sort': 'newest', 'region': 'DE'}, key='fixture',
                    show_anime=True, page_number=number, size=1, cursor=decode_search_cursor(cursor))
                found.extend(data['results'])
                if not data['has_more']:
                    break
                cursor = data['cursor']
        self.assertEqual([(row['tmdb_id'], row['release_date']) for row in found],
            [(1561726, day(1)), (990100, day(2)), (990101, day(3))])
        self.assertEqual(len({row['release_event'] for row in found}), len(found))

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'evidence-test-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')
from core import contributor_evidence as evidence


FILTERS = {'min_runtime':30, 'excluded_genres':[]}


def film(**values):
    return {'id':1, 'media_type':'movie', 'release_date':'2025-01-01', 'vote_count':500, **values}


class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_portrait_miss_is_explicit_and_uses_the_existing_profile_expiry(self):
        profile = {'id': 42, 'name': 'Fixture', 'imdb_id': 'nm42',
                   'combined_credits': {'cast': [film()], 'crew': []}}
        for fields, expected in (({}, 'unknown'), ({'profile_path': None}, 'missing'),
                                 ({'profile_path': '//wrong.test/x.jpg'}, 'unknown'),
                                 ({'profile_path': '/new.jpg'}, 'available')):
            payload = await evidence.person_evidence({**profile, **fields}, 42)
            observation = payload['person_portrait']
            self.assertEqual(observation['provider'], 'tmdb')
            self.assertEqual(observation['state'], expected)
            self.assertEqual(observation['recheck_after'], evidence.evidence_expiry(payload).isoformat())
            self.assertLess(observation['checked_at'], observation['recheck_after'])
            self.assertEqual(payload['person_identity']['imdb_id'], 'nm42')
            if expected == 'unknown':
                self.assertNotIn('profile_path', payload['person_profile'])

    def test_people_existence_retains_full_summary_eligibility_and_skips_remaining_credits(self):
        rows = [film(id=1, adult=True), film(id=2, runtime=2),
                film(id=3, genre_ids=[99]), film(id=4, character='Self (archive footage)'),
                film(id=5, genre_ids=[16], original_language='ja'),
                film(id=6, runtime=90, job='Director'), film(id=7, runtime=100, job='Director')]
        for section, field in (('actor', 'cast'), ('staff', 'crew')):
            for complete in (False, True):
                for size in range(len(rows) + 1):
                    for filters in (FILTERS, {**FILTERS, 'excluded_genres': [99]},
                                    {**FILTERS, 'min_runtime': 1000}):
                        for anime in (False, True):
                            payload = {field: rows[:size], 'complete': complete}
                            full = evidence.work_summary(payload, section, filters, anime)
                            existence = evidence.work_summary(payload, section, filters, anime, existence_only=True)
                            self.assertEqual(existence is None, full is None)
                            self.assertEqual(bool(existence and existence['works']), bool(full and full['works']))
        with patch.object(evidence, 'eligible_work', wraps=evidence.eligible_work) as check:
            evidence.work_summary({'cast': [film(), *rows]}, 'actor', FILTERS, True, existence_only=True)
            self.assertEqual(check.call_count, 1)

    def test_existence_cache_cannot_replace_full_counts_or_another_role(self):
        evidence._summary_cache._store.clear()
        payload = {'cast': [film(), film(id=2)], 'crew': [], 'complete': True,
            '_fresh': True, '_cache_identity': ['person', 123, 'existence', 'expiry']}
        self.assertEqual(evidence.work_summary(payload, 'actor', FILTERS, True, existence_only=True)['works'], 1)
        self.assertEqual(evidence.work_summary(payload, 'actor', FILTERS, True)['works'], 2)
        self.assertEqual(evidence.work_summary(payload, 'staff', FILTERS, True, existence_only=True)['works'], 0)

    def test_raw_evidence_is_shared_across_filters_and_company_groups(self):
        other = {**FILTERS, 'excluded_genres':[99], 'min_popularity':1000}
        self.assertEqual(evidence.evidence_key('person',1,FILTERS,True), evidence.evidence_key('person',1,other,False))
        self.assertEqual(evidence.evidence_key('studio',1,FILTERS,True), evidence.evidence_key('studio',1,other,False))
        self.assertNotEqual(evidence.evidence_key('studio',1,FILTERS,True), evidence.evidence_key('studio',1,{**FILTERS,'min_runtime':1000},True))
        self.assertEqual(evidence.evidence_key('studio',429,FILTERS,True),evidence.evidence_key('studio',9993,FILTERS,True))

    def test_visibility_role_filters_deduplication_and_unknown_are_distinct(self):
        self.assertIsNone(evidence.work_summary(None,'actor',FILTERS,True))
        self.assertIsNone(evidence.work_summary({'complete':False},'studio',FILTERS,True))
        self.assertEqual(evidence.work_summary({'complete':True},'studio',FILTERS,True)['works'],0)
        rows = [film(),film(),film(id=2,adult=True),film(id=3,character='Self (archive footage)'),film(id=4,runtime=2)]
        self.assertEqual(evidence.work_summary({'cast':rows},'actor',FILTERS,True)['works'],1)
        anime = film(genre_ids=[16],original_language='ja')
        self.assertEqual(evidence.work_summary({'cast':[anime]},'actor',FILTERS,False)['works'],0)

    def test_policy_negative_summaries_reuse_credit_scan_and_expire_with_evidence(self):
        evidence._summary_cache._store.clear()
        payload={'cast':[film(runtime=10)],'complete':True,'_fresh':True,
                 '_cache_identity':['person',1,'v3','expiry-1']}
        with patch.object(evidence,'eligible_work',wraps=evidence.eligible_work) as check:
            self.assertEqual(evidence.work_summary(payload,'actor',FILTERS,True)['works'],0)
            self.assertEqual(evidence.work_summary(payload,'actor',FILTERS,True)['works'],0)
            self.assertEqual(check.call_count,1)
            self.assertEqual(evidence.work_summary(payload,'actor',{**FILTERS,'min_runtime':0},True)['works'],1)
            self.assertEqual(check.call_count,2)
            evidence.work_summary({**payload,'_fresh':False},'actor',FILTERS,True)
            self.assertEqual(check.call_count,3)

    async def test_verification_fetches_person_once_and_preserves_both_roles(self):
        profile={'id':7,'combined_credits':{'cast':[film()],'crew':[film(job='Director')]}}
        with patch.object(evidence.tmdb,'get_person',AsyncMock(return_value=profile)) as provider:
            data=await evidence.load_evidence({'kind':'person','native_id':7},'key')
        self.assertEqual(provider.await_count,1)
        self.assertEqual(evidence.work_summary(data,'actor',FILTERS,True)['works'],1)
        self.assertEqual(evidence.work_summary(data,'staff',FILTERS,True)['works'],1)

    def test_cached_movie_candidate_joins_only_the_same_verified_game_provider_identity(self):
        from core.contributor_search import merge_game_matches
        groups={'actor':[{'key':'tmdb:10','name':'Actor','_native':10,'roles':['Actor'],'image':'portrait'},
            {'key':'tmdb:20','name':'Actor','_native':20,'roles':['Actor'],'image':None}],'staff':[],'studio':[]}
        games={'actor':[{'key':'catalogue:1','name':'Actor','_native':10,'roles':['Voice actor'],
            'image':None,'url':'/actors/catalogue:1?media_type=game','_works':1}],'staff':[],'studio':[]}
        result=merge_game_matches(groups,games)['actor']
        self.assertEqual([row['key'] for row in result],['catalogue:1','tmdb:20'])
        self.assertEqual((result[0]['url'],result[0]['image']),('/actors/catalogue:1','portrait'))

    async def test_studio_verification_is_two_calls_and_continues_instead_of_inventing_empty(self):
        key,config=evidence.evidence_key('studio',429,FILTERS,True)
        job={'kind':'studio','config':config,'payload':None}
        movies=AsyncMock(return_value={'results':[], 'total_pages':3})
        series=AsyncMock(return_value={'results':[], 'total_pages':0})
        with patch.object(evidence.tmdb,'discover_movies',movies),patch.object(evidence.tmdb,'discover_shows',series):
            data=await evidence.load_evidence(job,'key')
            self.assertFalse(data['complete'])
            self.assertEqual(data['pages'],{'movie':2,'series':None})
            movies.return_value={'results':[film()], 'total_pages':3}
            data=await evidence.load_evidence({**job,'payload':data},'key')
        self.assertTrue(data['complete'])
        self.assertEqual(movies.await_count,2)
        self.assertEqual(series.await_count,1)
        self.assertEqual(movies.call_args.kwargs['with_companies'],'429|9993|165407')

    async def test_studio_sample_uses_popularity_and_keeps_provider_runtime_without_personal_categories(self):
        _,config=evidence.evidence_key('studio',7,{'min_runtime':90,'excluded_genres':[99],'min_popularity':25},False)
        provider=AsyncMock(return_value={'results':[film(popularity=80,genre_ids=[99])],'total_pages':1})
        with patch.object(evidence.tmdb,'discover_movies',provider),patch.object(evidence.tmdb,'discover_shows',provider):
            payload=await evidence.load_evidence({'kind':'studio','config':config},'key')
        movie_call=provider.await_args_list[0].kwargs
        self.assertEqual(movie_call['minimum_runtime'],90)
        self.assertEqual(movie_call['excluded_genre_ids'],[])
        self.assertEqual(movie_call['sort_by'],'popularity.desc')
        self.assertEqual(evidence.work_summary(payload,'studio',{'min_runtime':90,'excluded_genres':[99],'min_popularity':25},False)['works'],0)
        self.assertGreater(evidence.work_summary(payload,'studio',{'min_runtime':90,'excluded_genres':[],'min_popularity':25},True)['works'],0)

    async def test_malformed_provider_data_is_not_verified_empty(self):
        with patch.object(evidence.tmdb,'get_person',AsyncMock(return_value={'id':7})):
            with self.assertRaises(ValueError):
                await evidence.load_evidence({'kind':'person','native_id':7},'key')

    async def test_studio_eligibility_has_a_lifetime_budget_when_every_work_is_excluded(self):
        job={'kind':'studio','native_id':7,'config':{'companies':[7], 'filters':FILTERS,'show_anime':True}}
        provider=AsyncMock(return_value={'results':[], 'total_pages':500})
        with patch.object(evidence.tmdb,'discover_movies',provider),patch.object(evidence.tmdb,'discover_shows',provider):
            first=await evidence.load_evidence(job,'key')
            last=await evidence.load_evidence({**job,'payload':first},'key')
        self.assertTrue(last['complete'])
        self.assertEqual(last['scope'],'eligibility_sample')
        self.assertEqual(last['pages'],{'movie':None,'series':None})
        self.assertEqual(provider.await_count,4)

    async def test_actor_full_credits_override_shortlist_and_empty_results_stay_out(self):
        from core import contributor_search as search
        def person(native, name, known):
            return {'key':f'tmdb:{native}','name':name,'_native':native,'_known_for':known}
        groups={'actor':[person(1,'Empty',[film()]),person(2,'Beyond shortlist',[film(vote_count=1)]),
            person(3,'Unknown',[film(runtime=2)]),person(4,'Known',[film()])], 'staff':[]}
        key=lambda native:evidence.evidence_key('person',native,FILTERS,True)[0]
        payloads={key(1):{'cast':[], 'complete':True},key(2):{'cast':[film()], 'complete':True}}
        async def read(db, jobs, viewer, *, established, **options):
            await established(payloads)
            return payloads, True
        with patch.object(search,'result_filters',AsyncMock(return_value=FILTERS)),patch.object(
            search,'local_evidence',AsyncMock(return_value={})),patch.object(
            search,'cached_evidence',AsyncMock(side_effect=read)),patch.object(
            search.tmdb,'get_person',AsyncMock(side_effect=AssertionError('No inline verification'))):
            pending=await search.verified_people(SimpleNamespace(get=AsyncMock(return_value=None)),SimpleNamespace(id=1),groups,'key')
        self.assertTrue(pending)
        self.assertEqual([r['name'] for r in groups['actor']],['Beyond shortlist','Known'])

    async def test_quick_people_verification_bounds_jobs_and_local_candidates(self):
        from core import contributor_search as search
        groups = {section: [{'key': f'tmdb:{i}', '_native': i, '_known_for': [film(job='Director')]}
                           for i in range(1, 31)] for section in ('actor', 'staff')}
        groups['staff'][0]['_known_for'] = [film(runtime=2)]
        async def read(db,jobs,viewer,**options):
            await options['established']({})
            return {},True
        with patch.object(search, 'result_filters', AsyncMock(return_value=FILTERS)), \
             patch.object(search, 'local_evidence', AsyncMock(return_value={})) as local, \
             patch.object(search, 'cached_evidence', AsyncMock(side_effect=read)) as cached:
            await search.verified_people(SimpleNamespace(get=AsyncMock(return_value=None)),
                SimpleNamespace(id=1), groups, 'key')
        self.assertEqual(len(cached.await_args.args[1]), 8)
        self.assertEqual([len(call.args[1]) for call in local.await_args_list], [1])
        self.assertEqual([len(group) for group in groups.values()], [8, 7])

import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'steam-test-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from core.steam import SteamError, SteamSource, achievement_data, parse_profile
from core.steam_sync import achievement_due, imported_progress_games
from routers.steam import Draft, selected_games
from core.steam_companions import fold_library


class SteamTests(unittest.IsolatedAsyncioTestCase):
    def test_tmodloader_is_folded_into_terraria(self):
        rows = fold_library([
            {'app_id': '105600', 'playtime_minutes': 120, 'last_played': 10},
            {'app_id': '1281930', 'playtime_minutes': 45, 'last_played': 20},
            {'app_id': '20', 'playtime_minutes': 1, 'last_played': None},
        ])
        self.assertEqual([row['app_id'] for row in rows], ['105600', '20'])
        self.assertEqual((rows[0]['playtime_minutes'], rows[0]['last_played']), (165, 20))

    def test_tmodloader_is_hidden_when_terraria_is_not_owned(self):
        self.assertEqual(fold_library([{'app_id': '1281930', 'playtime_minutes': 45}]), [])

    def test_imported_progress_keeps_legacy_checkpoints_in_achievement_sync(self):
        state = type('State', (), {'checkpoints': {'105600': {'playtime_minutes': 90}}})()
        self.assertEqual(imported_progress_games(state, ['105600']),
                         [{'app_id': '105600', 'playtime_minutes': 90, 'last_played': None}])

    async def test_wishlist_checks_steam_result_count_and_private_cache_boundary(self):
        import httpx
        from contextlib import asynccontextmanager
        from core.catalogue_providers import ProviderHTTP

        @asynccontextmanager
        async def lane(_):
            yield

        for result, items, count, valid in [('1',[{'appid':40,'priority':0,'date_added':100}],1,True),
                ('1',[],0,True),('15',[],0,False),('1',[{'appid':40}],2,False),
                ('1',[{'appid':40},{'appid':40}],2,False),('1',[{'appid':True}],1,False)]:
            requests=[]
            def respond(request):
                requests.append(request)
                data={'count':count} if 'GetWishlistItemCount' in request.url.path else {'items':items}
                return httpx.Response(200,headers={'x-eresult':result},json={'response':data})
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                http=ProviderHTTP(client=client)
                with patch.object(http,'lane',side_effect=lane):
                    source=SteamSource(http=http,key=None)
                    if valid:
                        self.assertEqual(len(await source.wishlist('76561198000000000')),count)
                    else:
                        with self.assertRaises(SteamError):
                            await source.wishlist('76561198000000000')
                    # Personal responses never become a shared HTTP-cache hit.
                    first=len(requests)
                    try:await source.wishlist('76561198000000000')
                    except SteamError:pass
                    self.assertGreater(len(requests),first)
                    self.assertTrue(all('key' not in request.url.params for request in requests))

    async def test_wishlist_uses_user_rank_with_unranked_last_and_stable_ties(self):
        http = AsyncMock()
        http.request.side_effect = [{'response': {'items': [
            {'appid':10,'priority':0}, {'appid':20,'priority':3},
            {'appid':30,'priority':1}, {'appid':40}, {'appid':50,'priority':3},
            {'appid':60,'priority':True}, {'appid':70,'priority':-1}]}},
            {'response': {'count':7}}]
        games = await SteamSource(http=http,key=None).wishlist('76561198000000000')
        self.assertEqual([row['app_id'] for row in games],['30','20','50','10','40','60','70'])
        self.assertEqual([row['wishlist_rank'] for row in games],[1,3,3,None,None,None,None])
        self.assertEqual(http.request.await_count,2)

    async def test_software_catalog_uses_public_type_filter_and_complete_pagination(self):
        http = AsyncMock()
        source = SteamSource(http=http, key='test-key')
        http.request.side_effect = [
            {'response': {'apps': [{'appid': 431960}], 'have_more_results': True, 'last_appid': 431960}},
            {'response': {'apps': [{'appid': 1091501}], 'have_more_results': False}}]
        self.assertEqual(await source.software(), {'431960', '1091501'})
        first, second = http.request.await_args_list
        self.assertEqual(first.args[2], 'https://api.steampowered.com/IStoreService/GetAppList/v1/')
        self.assertEqual(first.kwargs['params']['include_games'], 'false')
        self.assertEqual(first.kwargs['params']['include_software'], 'true')
        self.assertEqual(second.kwargs['params']['last_appid'], 431960)
        self.assertNotIn('steamid', first.kwargs['params'])
        self.assertNotEqual(first.kwargs.get('cache'), False)
        from core.catalogue_providers import ProviderError
        for raw in ({}, {'response': {'apps': [{'appid': True}]}},
                {'response': {'apps': [{'appid': 20}], 'have_more_results': True, 'last_appid': 0}}):
            http.request.side_effect = None; http.request.return_value = raw
            with self.assertRaises(ProviderError):
                await source.software()

    async def test_mapping_projection_reuses_known_ids_and_keeps_components_selectable(self):
        from core import steam_targets
        from core.steam_sync import now
        from types import SimpleNamespace
        from unittest.mock import patch
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda:[('10',1,'100')])))
        evidence = {'version':1,'state':'bound','igdb_id':'200','game_class':'game','checked_at':now().isoformat()}
        games = [{'app_id':app} for app in ('10','20','30','40','212910')]
        with patch.object(steam_targets,'targets',AsyncMock(return_value={})), patch.object(
            steam_targets.steam_cache,'public_metadata',AsyncMock(return_value={
                '20':{'igdb_classification':evidence},
                '30':{'igdb_classification':{'state':'unmatched'}}})):
            result = await steam_targets.import_states(db,games)
            self.assertEqual(result,{'10':'ready','20':'ready','30':'unavailable','40':'pending','212910':'pending'})
            result = await steam_targets.import_states(db,games,settled=True)
            self.assertEqual(result,{'10':'ready','20':'ready','30':'unavailable','40':'unavailable','212910':'ready'})
            with patch.object(steam_targets.settings, 'steam_web_api_key', 'configured'):
                self.assertEqual((await steam_targets.import_states(db,games))['30'], 'pending')
                self.assertEqual((await steam_targets.import_states(db,games,settled=True))['30'], 'unavailable')

    def test_import_requires_recent_complete_exact_identity_evidence(self):
        from core.steam_sync import verified_import_native, now
        evidence = {'version':1,'state':'bound','igdb_id':'11208','checked_at':now().isoformat()}
        self.assertEqual(verified_import_native(evidence),'11208')
        for changes in ({'state':'ambiguous'}, {'state':'partial'}, {'version':2},
                        {'checked_at':(now()-timedelta(days=31)).isoformat()},
                        {'checked_at':(now()+timedelta(days=1)).isoformat()},
                        {'checked_at':'invalid'}, {'checked_at':None},
                        {'igdb_id':'0'}, {'igdb_id':'2147483648'}, {'igdb_id':'wrong'}):
            with self.subTest(changes=changes):
                self.assertIsNone(verified_import_native({**evidence,**changes}))
        self.assertIsNone(verified_import_native(None))

    def test_profile_forms_and_untrusted_urls(self):
        native = '76561198000000000'
        for value in (native, f'https://steamcommunity.com/profiles/{native}/', f'steamcommunity.com/profiles/{native}?l=english', f'http://www.steamcommunity.com/profiles/{native}'):
            self.assertEqual(parse_profile(value), ('id', native))
        for value in ('some-player', 'https://steamcommunity.com/id/some-player/', 'steamcommunity.com/id/some-player'):
            self.assertEqual(parse_profile(value), ('vanity', 'some-player'))
        self.assertEqual(parse_profile('76561202255233023'), ('id', '76561202255233023'))
        for value in ('https://evil.test/id/name', 'https://steamcommunity.com.evil.test/id/name', 'https://user@steamcommunity.com/id/name', 'https://steamcommunity.com:90/id/name', 'https://steamcommunity.com/profiles/123', '123', 'steamcommunity.com/id/name/games', '', 'https://steamcommunity.com/id/%2Fetc'):
            with self.subTest(value=value), self.assertRaises(SteamError):
                parse_profile(value)

    async def test_profile_and_library_privacy_and_no_shared_personal_cache(self):
        http = AsyncMock()
        source = SteamSource(http=http, key='private-test-key')
        http.request.return_value = {'response': {'players': [{'steamid': '76561198000000000', 'communityvisibilitystate': 1}]}}
        with self.assertRaisesRegex(SteamError, 'private'):
            await source.profile('76561198000000000')
        http.request.return_value = {'response': {}}
        with self.assertRaisesRegex(SteamError, 'Game details'):
            await source.library('76561198000000000')
        http.request.return_value = {'response': {'game_count': 0}}
        self.assertEqual(await source.library('76561198000000000'), [])
        self.assertTrue(all(call.kwargs['cache'] is False for call in http.request.await_args_list))

    def test_unknown_stats_never_become_zero_and_completion_uses_denominator(self):
        self.assertIsNone(achievement_data({'playerstats': {'success': False}})['achievement_count'])
        self.assertIsNone(achievement_data({'playerstats': {'success': True}})['achievement_count'])
        self.assertEqual(achievement_data({'playerstats': {'success': True, 'achievements': [{'achieved': 1}, {'achieved': 0}]}}),
                         {'achievement_count': 1, 'achievement_total': 2})
        rows = [{'apiname': 'A0', 'achieved': 1}, {'apiname': 'A1', 'achieved': 0}]
        self.assertEqual(achievement_data({'playerstats': {'success': True, 'achievements': rows}}),
                         {'achievement_count': 1, 'achievement_total': 2, 'achievement_flags': {'A0': 1, 'A1': 0}})
        rows[1]['apiname'] = 'A0'
        self.assertNotIn('achievement_flags', achievement_data({'playerstats': {'success': True, 'achievements': rows}}))

    def test_selection_or_thresholds_manual_overrides_reset_and_unknown(self):
        rows = [{'app_id': '1', 'playtime_minutes': 30, 'achievement_count': None},
                {'app_id': '2', 'playtime_minutes': 0, 'achievement_count': 1},
                {'app_id': '3', 'playtime_minutes': 5, 'achievement_count': 0}]
        draft = Draft(generation=1)
        self.assertEqual(selected_games(rows, draft), ['1', '2'])
        draft.overrides = {'1': False, '3': True}
        draft.minimum_playtime = 0
        self.assertEqual(selected_games(rows, draft), ['2', '3'])
        self.assertEqual(selected_games(rows, Draft(generation=1)), ['1', '2'])

    def test_achievement_polling_checks_changed_and_daily_quiet_games(self):
        stamp = datetime(2026, 10, 31, 12)
        row = {'playtime_minutes': 45}
        prior = {'observed_playtime_minutes': 45, 'achievement_checked_at': stamp.isoformat()}
        self.assertFalse(achievement_due(row, prior, stamp))
        self.assertTrue(achievement_due({'playtime_minutes': 46}, prior, stamp))
        self.assertTrue(achievement_due(row, prior, stamp + timedelta(days=1)))

    async def test_visible_card_release_date_uses_shared_public_store_without_player_credentials(self):
        http = AsyncMock()
        source = SteamSource(http=http, key=None)
        http.request.return_value = {'1245620': {'success': True, 'data': {'steam_appid': 1245620, 'release_date': {'date': '25 Feb, 2022'}}}}
        self.assertEqual(await source.metadata('1245620'), {'release_date': '2022-02-25'})
        call = http.request.await_args
        self.assertNotIn('key', call.kwargs.get('params', {}))
        self.assertNotEqual(call.kwargs.get('cache'), False)

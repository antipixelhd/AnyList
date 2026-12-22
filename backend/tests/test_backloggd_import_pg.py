"""Backloggd upload, catalogue eligibility and additive game-list writes."""
import asyncio
from collections import Counter, OrderedDict
from contextlib import nullcontext
import json
import re
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select

import test_games_pg as fixture
from core import backloggd_import
from core.catalogue_providers import ProviderError, ProviderHTTP
from core.local_authority import is_local
from core.config import settings
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueRelationship, GameRelease
from models.games import GameEntry


PATH = '/tracking/games/import/backloggd'


def row(native, title, status='', **log):
    return {'id': str(native), 'name': title, 'game_log': {'status': status, **log}}


@unittest.skipUnless(fixture.URL, 'Requires disposable Games PostgreSQL')
class BackloggdImportTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.GamesDatabaseTests.asyncSetUp
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def test_indexed_edition_and_update_do_not_wait_for_igdb(self):
        async with self.Session() as db:
            db.add(CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id='8700', source='igdb'))
            await db.commit()
            links = {'8701': ('Deluxe edition', '8700'), '8703': ('Content update', None)}
            with patch.object(backloggd_import, 'local_links', return_value=links), patch.object(
                    backloggd_import.GameBrowseSources, 'igdb') as remote:
                result = await backloggd_import.preview(db, self.user.id,
                    [row(8701, 'Deluxe edition', 'completed'), row(8703, 'Content update', 'played')])
            remote.assert_not_awaited()
            self.assertEqual([g.work_id for g in result.games], [self.base])
            self.assertEqual([g.title for g in result.ignored], ['Content update'])

    async def test_remote_edition_becomes_local_release_and_children_are_visible(self):
        async with self.Session() as db:
            db.add_all([CatalogueIdentity(entity_id=work, namespace='igdb.game', external_id=native, source='igdb')
                        for work, native in ((self.base, '8700'), (self.dlc, '8702'))])
            await db.commit()
            records = [row(8701, 'Deluxe edition', 'completed'), row(8702, 'Playable DLC', 'played'),
                       row(8703, 'Content update', 'played')]
            parent = {'id': 8700, 'name': 'Elden fixture', 'game_type': 0}
            versions = [{'id': 8701, 'name': 'Deluxe edition', 'game_type': 3, 'version_parent': parent},
                        {'id': 8703, 'name': 'Content update', 'game_type': 14, 'version_parent': parent}]
            with patch.object(backloggd_import.GameBrowseSources, 'igdb', return_value=versions):
                result = await backloggd_import.preview(db, self.user.id, records)
            self.assertEqual([(g.work_id, g.title) for g in result.games], [(self.base, 'Elden fixture')])
            self.assertCountEqual([g.title for g in result.ignored], ['Playable DLC', 'Content update'])
            self.assertTrue(all('standalone' in g.reason for g in result.ignored))
            release = (await db.scalars(select(GameRelease).where(GameRelease.platform_id == '8701'))).one()
            self.assertEqual(release.work_id, self.base)
            self.assertEqual(await backloggd_import.catalogue_works(db, ['8701', '8703']), {})
            with patch.object(backloggd_import.GameBrowseSources, 'igdb') as remote:
                again = await backloggd_import.preview(db, self.user.id, records[:2])
            remote.assert_not_awaited()
            self.assertEqual(again.games, result.games)
            self.assertEqual([g.title for g in again.ignored], ['Playable DLC'])
            selection = [backloggd_import.ImportGame(work_id=work, status='completed')
                         for work in (release.entity_id, self.dlc, self.base)]
            applied = await backloggd_import.apply(db, self.user.id, selection)
            self.assertEqual([g.work_id for g in applied.games], [self.base])
            self.assertEqual(len(applied.ignored), 2)

    async def test_verified_local_release_bundle_tracks_original(self):
        async with self.Session() as db:
            bundle = CatalogueEntity(kind='game', name='Collector package', attributes={'game_class': 'bundle'})
            db.add(bundle)
            await db.flush()
            db.add_all([CatalogueIdentity(entity_id=bundle.id, namespace='igdb.game', external_id='8801', source='igdb'),
                        CatalogueRelationship(source_id=bundle.id, target_id=self.base, provider='igdb',
                            relation='version', attributes={'edition_type': 'release_bundle', 'source_active': True})])
            await db.commit()
            with patch.object(backloggd_import.GameBrowseSources, 'igdb') as remote:
                result = await backloggd_import.preview(db, self.user.id, [row(8801, bundle.name, 'played')])
            remote.assert_not_awaited()
            self.assertEqual([g.work_id for g in result.games], [self.base])

    async def test_local_catalogue_misses_do_not_abort_preview(self):
        async with self.Session() as db:
            work = await db.get(CatalogueEntity, self.base)
            work.attributes = {**work.attributes, 'alternative_names': ['Alternate title']}
            db.add_all([CatalogueIdentity(entity_id=entity, namespace='igdb.game', external_id=native, source='igdb')
                        for entity, native in ((self.base, '8501'), (self.unknown, '8502'))])
            await db.commit()
        records = [row(8501, 'Alternate title', 'played'), row(8502, 'Wrong title', 'played'),
                   row(8503, 'Missing game', 'completed')]
        async def remote(request):
            if request.url.host == 'id.twitch.tv':
                return httpx.Response(200, json={'access_token': 'fixture'})
            self.assertEqual(request.url.path, '/v4/games')
            self.assertIn(b'where id=(8502,8503)', request.content)
            self.assertFalse(is_local('igdb'))

            async def other_task():
                return is_local('igdb')

            self.assertTrue(await asyncio.create_task(other_task()))
            return httpx.Response(200, json=[{'id': 8503, 'name': 'Missing game', 'game_type': 0}])

        async with self.Session() as db:
            with (
                patch.object(settings, 'local_igdb_available', True),
                patch.object(settings, 'igdb_client_id', 'backloggd-test'),
                patch.object(settings, 'igdb_client_secret', 'fixture'),
                patch('core.catalogue_providers._cache', OrderedDict()),
                patch('core.catalogue_providers._tokens', {}),
                patch.object(ProviderHTTP, 'lane', return_value=nullcontext()),
                patch.object(ProviderHTTP, 'open_client', side_effect=lambda: httpx.AsyncClient(
                    transport=httpx.MockTransport(remote))),
            ):
                result = await backloggd_import.preview(db, self.user.id, records)
                self.assertTrue(is_local('igdb'))
                with self.assertRaises(ProviderError) as blocked:
                    await backloggd_import.GameBrowseSources().igdb('games', 'fields id;')
                self.assertEqual(blocked.exception.code, 'local_authority_only')
                works = await backloggd_import.catalogue_works(db, ['8503'])
                self.assertEqual([g.work_id for g in result.games], [self.base, works['8503'].id])
                self.assertEqual([g.reason for g in result.ignored], ['No matching catalogue game'])

    async def test_like_alone_does_not_import_default_completion(self):
        liked = row(8601, 'Liked only', 'completed', game_liked=True, is_play=False,
                    is_playing=False, is_backlog=False, is_wishlist=False)
        async with self.Session() as db:
            with patch.object(backloggd_import.GameBrowseSources, 'igdb') as igdb:
                result = await backloggd_import.preview(db, self.user.id, [liked])
        igdb.assert_not_awaited()
        self.assertEqual(result.games, [])
        self.assertEqual(result.ignored[0].reason, 'No supported Backloggd status')
        self.assertEqual(backloggd_import.status_for({**liked['game_log'], 'is_play': True}), 'completed')

    async def test_preview_and_import_are_additive(self):
        records = [
            row(8101, 'First Game', 'completed', rating=8, total_hours=103, total_minutes=5),
            row(8102, 'Second Game', 'played', rating=0),
            row(8103, 'Third Game', 'shelved'),
            row(8104, 'Fourth Game', 'retired'),
            row(8105, 'Fifth Game', 'completed', is_playing=True),
            row(8106, 'Sixth Game', 'completed', is_wishlist=True),
            row(8101, 'First Game', 'played'),
            row(8107, 'Wrong Name', 'played'),
            row(8108, 'Mobile Game', 'completed'),
            row(8109, 'Expansion', 'completed'),
            row(8110, 'Missing Game', 'completed'),
            row(8111, 'Unknown Status', 'unknown'),
            row(8112, 'Abandoned Game', 'abandoned', is_play=True),
            row(8113, 'Another Retired Game', ' Retired ', is_play=True),
        ]
        records[0]['playthroughs'] = {
            '20': {'hours_played': 10, 'hours_finished': 3},
            '10': {'hours_played': 24, 'mins_played': 30, 'hours_finished': 20, 'mins_finished': 12},
            '30': {'sync_sessions': True, 'play_dates': [{'hours': 2}, {'minutes': 15}]},
        }
        provider = {int(r['id']): {'id': int(r['id']), 'name': r['name'], 'game_type': 0} for r in records[:6]}
        provider.update({8107: {'id': 8107, 'name': 'Different Name', 'game_type': 0},
            8108: {'id': 8108, 'name': 'Mobile Game', 'game_type': 0, 'platforms': [{'id': 34, 'name': 'Android'}]},
            8109: {'id': 8109, 'name': 'Expansion', 'game_type': 2},
            8112: {'id': 8112, 'name': 'Abandoned Game', 'game_type': 0},
            8113: {'id': 8113, 'name': 'Another Retired Game', 'game_type': 0}})

        async def catalogue_rows(endpoint, query):
            self.assertEqual(endpoint, 'games')
            ids = re.search(r'where id=\(([0-9,]+)\)', query)[1].split(',')
            return [provider[int(native)] for native in ids if int(native) in provider]

        with patch.object(backloggd_import.GameBrowseSources, 'igdb', side_effect=catalogue_rows) as igdb:
            response = await self.client.post(f'{PATH}/preview', content=b'\xef\xbb\xbf'+json.dumps(records).encode())
        self.assertEqual(response.status_code, 200, response.text)
        igdb.assert_awaited_once()
        result = response.json()
        self.assertEqual(Counter(g['status'] for g in result['games']),
            {'completed': 1, 'played': 3, 'paused': 1, 'dropped': 1, 'playing': 1, 'planning': 1})
        self.assertEqual({g['title']: g['status'] for g in result['games'] if g['source_status'] == 'retired'},
                         {'Fourth Game': 'played', 'Another Retired Game': 'played'})
        self.assertEqual(next(g['status'] for g in result['games'] if g['title'] == 'Abandoned Game'), 'dropped')
        self.assertEqual(len(result['ignored']), 6)

        async with self.Session() as db:
            self.assertIsNone(await db.scalar(select(GameEntry.id).where(GameEntry.user_id == self.user.id)))
            # Simulate a user adding one game on another device while reviewing.
            second = await db.scalar(select(CatalogueIdentity.entity_id).where(CatalogueIdentity.external_id == '8102'))
            db.add(GameEntry(user_id=self.user.id, work_id=second, status='planning', score=5))
            await db.commit()

        selected = [{key: g[key] for key in ('work_id', 'status', 'score', 'total_seconds', 'completion_seconds')}
                    for g in result['games']]
        self.assertEqual((selected[0]['total_seconds'], selected[0]['completion_seconds']), (132480, 72720))
        selected[0]['score'] = 8.5
        selected[-1]['status'] = 'paused'
        response = await self.client.post(PATH, json={'games': selected})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()['games']), 7)
        self.assertEqual(response.json()['ignored'], [])
        repeated = await self.client.post(PATH, json={'games': selected})
        self.assertEqual(repeated.json()['games'], [])
        self.assertEqual(repeated.json()['ignored'], [])

        async with self.Session() as db:
            first = await db.scalar(select(GameEntry).where(GameEntry.work_id == selected[0]['work_id']))
            self.assertEqual((first.score, first.total_seconds, first.finish_date, first.completion_seconds,
                              first.completion_source), (8.5, 132480, None, 72720, 'backloggd'))
            existing = await db.scalar(select(GameEntry).where(GameEntry.work_id == second))
            self.assertEqual((existing.status, existing.score), ('planning', 5))
            for title, expected_status in [('Fourth Game', 'played'), ('Another Retired Game', 'paused')]:
                work_id = next(g['work_id'] for g in result['games'] if g['title'] == title)
                self.assertEqual(await db.scalar(select(GameEntry.status).where(GameEntry.work_id == work_id)),
                                 expected_status)

        with patch.object(backloggd_import.GameBrowseSources, 'igdb', new_callable=AsyncMock) as igdb:
            response = await self.client.post(f'{PATH}/preview', json=records[:6])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['games'], [])
        self.assertEqual(response.json()['ignored'], [])
        igdb.assert_not_awaited()

    async def test_existing_entries_only_fill_missing_facts(self):
        from datetime import date

        async with self.Session() as db:
            cover = 'https://images.igdb.com/igdb/image/upload/t_cover_big/front.jpg'
            work = await db.get(CatalogueEntity, self.base)
            work.image_url = cover
            db.add_all([CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id='8301', source='igdb'),
                        CatalogueIdentity(entity_id=self.unknown, namespace='igdb.game', external_id='8302', source='igdb'),
                        GameEntry(user_id=self.user.id, work_id=self.base, status='playing', total_seconds=0,
                                  start_date=date(2023, 1, 1)),
                        GameEntry(user_id=self.user.id, work_id=self.unknown, status='played', score=9)])
            await db.commit()
            game = row(8301, work.name, 'retired', rating=8, total_hours=5)
            game['playthroughs'] = {'1': {'start_date': '2022-12-12', 'finish_date': '2023-01-17'}}
            full = row(8302, 'No Steam fixture', 'completed', rating=6)
            result = await backloggd_import.preview(db, self.user.id, [game, full, full])
            self.assertEqual(result.ignored, [])
            self.assertEqual(len(result.games), 1)
            picked = result.games[0]
            self.assertIsNone(picked.source_status)
            self.assertEqual((picked.existing, picked.status, picked.score, picked.start_date, picked.finish_date,
                picked.total_seconds, picked.image_url), (True, 'playing', 8, None, date(2023, 1, 17), None, cover))
            entry = await db.scalar(select(GameEntry).where(GameEntry.work_id == self.base))
            entry.score = 6.5  # A score saved after the preview is no longer missing.
            await db.commit()
            selection = backloggd_import.ImportGame.model_validate(
                picked.model_dump(exclude={'title', 'image_url', 'source_status'}))
            applied = await backloggd_import.apply(db, self.user.id, [selection])
            self.assertIsNone(applied.games[0].score)
            self.assertEqual((entry.status, entry.score, entry.total_seconds, entry.start_date, entry.finish_date, entry.revision),
                ('playing', 6.5, 0, date(2023, 1, 1), date(2023, 1, 17), 2))
            await db.delete(entry)
            await db.commit()
            self.assertEqual((await backloggd_import.apply(db, self.user.id, [selection])).games, [])

    async def test_optional_logs_and_port_evidence(self):
        export = backloggd_import.parse_export(b'[{"id":"8203","name":"Unlogged","playthroughs":{},"most_recent_playthrough_id":null}]')
        parent = {'id': 8201, 'name': 'Phone Original', 'game_type': 0, 'platforms': [{'id': 34, 'name': 'Android'}]}
        port = {'id': 8202, 'name': 'PC Port', 'game_type': 11, 'parent_game': parent,
                'platforms': [{'id': 6, 'name': 'PC (Microsoft Windows)'}]}
        async with self.Session() as db:
            missing = await backloggd_import.preview(db, self.user.id, export)
            self.assertEqual([(r.title, r.reason) for r in missing.ignored],
                             [('Unlogged', 'No supported Backloggd status')])
            with patch.object(backloggd_import.GameBrowseSources, 'igdb', new_callable=AsyncMock,
                              return_value=[parent, port]):
                result = await backloggd_import.preview(db, self.user.id, [
                    row(8202, 'PC Port', 'played'), row(8201, 'Phone Original', 'completed')])
            self.assertEqual([(g.title, g.status) for g in result.games], [('Phone Original', 'played')])
            self.assertEqual([r.title for r in result.ignored], ['Phone Original'])

    async def test_existing_playtime_does_not_block_first_completion(self):
        async with self.Session() as db:
            db.add_all([
                CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id='8401', source='igdb'),
                GameEntry(user_id=self.user.id, work_id=self.base, status='completed', total_seconds=144000,
                          completion_source='unknown'),
            ])
            await db.commit()
            entry = await db.scalar(select(GameEntry).where(GameEntry.work_id == self.base))
            work = await db.get(CatalogueEntity, self.base)
            game = row(8401, work.name, 'completed', total_hours=60)
            game['playthroughs'] = {'1': {'hours_finished': 19, 'finish_date': '2024-05-03'}}
            result = await backloggd_import.preview(db, self.user.id, [game])
            picked, = result.games
            self.assertEqual((picked.total_seconds, picked.completion_seconds, picked.finish_date.isoformat()),
                             (None, 68400, '2024-05-03'))
            selection = backloggd_import.ImportGame.model_validate(
                picked.model_dump(exclude={'title', 'image_url', 'source_status'}))
            applied = await backloggd_import.apply(db, self.user.id, [selection])
            self.assertEqual(applied.games[0].completion_seconds, 68400)
            self.assertEqual((entry.total_seconds, entry.completion_seconds, entry.completion_source),
                             (144000, 68400, 'backloggd'))
            self.assertEqual((await backloggd_import.apply(db, self.user.id, [selection])).games, [])

    async def test_rejects_invalid_files_and_reports_provider_outage(self):
        response = await self.client.post(f'{PATH}/preview', content=b'not json')
        self.assertEqual(response.status_code, 422, response.text)
        with patch.object(backloggd_import.GameBrowseSources, 'igdb', side_effect=ProviderError('bad_response')):
            response = await self.client.post(f'{PATH}/preview', json=[row(9000, 'Retry', 'played')])
        self.assertEqual(response.status_code, 503, response.text)
        self.viewer.games_access = False
        response = await self.client.post(f'{PATH}/preview', json=[])
        self.assertEqual(response.status_code, 403, response.text)

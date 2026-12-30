import json
import os
import sqlite3
import unittest

os.environ.setdefault('SECRET_KEY', 'bundle-local-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from core.game_edition_sources import local_bundle_links


class LocalBundleLinksTests(unittest.TestCase):
    def _make_capture(self, rows):
        con = sqlite3.connect(':memory:')
        con.execute('CREATE TABLE games (id INTEGER PRIMARY KEY, facts TEXT)')
        con.executemany(
            'INSERT INTO games (id, facts) VALUES (?, ?)',
            [(gid, json.dumps(doc)) for gid, doc in rows],
        )
        return con

    def test_lieat_chapters_inherit_unambiguous_bundle_steam_app(self):
        bundle = {
            'id': 35132,
            'name': 'LiEat',
            'game_type': {'id': 3, 'type': 'Bundle'},
            'external_games': [
                {'uid': '373770', 'url': 'https://store.steampowered.com/app/373770',
                 'external_game_source': {'name': 'Steam'}},
            ],
        }
        chapters = [
            (57906, {'id': 57906, 'name': 'LiEat I', 'game_type': {'id': 0, 'type': 'Main Game'},
                     'bundles': [{'id': 35132}]}),
            (81348, {'id': 81348, 'name': 'LiEat II', 'game_type': {'id': 0, 'type': 'Main Game'},
                     'bundles': [35132]}),
            (115202, {'id': 115202, 'name': 'LiEat III', 'game_type': {'id': 0, 'type': 'Main Game'},
                      'bundles': [{'id': 35132}]}),
        ]
        con = self._make_capture([(35132, bundle), *chapters])
        links = local_bundle_links(con, None, [57906, 81348, 115202, 35132])
        self.assertEqual(set(links.keys()), {'57906', '81348', '115202'})
        for gid in ('57906', '81348', '115202'):
            sources, target = links[gid]
            self.assertEqual(sources['steam_app_id'], '373770')
            self.assertEqual(sources['steam_bundle_id'], '35132')
            self.assertEqual(target['attributes']['game_class'], 'bundle')

    def test_ambiguous_multiple_steam_bundles_stay_unresolved(self):
        b1 = {
            'id': 10, 'name': 'Bundle A', 'game_type': {'id': 3, 'type': 'Bundle'},
            'external_games': [{'uid': '111', 'url': 'https://store.steampowered.com/app/111',
                                'external_game_source': {'name': 'Steam'}}],
        }
        b2 = {
            'id': 11, 'name': 'Bundle B', 'game_type': {'id': 3, 'type': 'Bundle'},
            'external_games': [{'uid': '222', 'url': 'https://store.steampowered.com/app/222',
                                'external_game_source': {'name': 'Steam'}}],
        }
        game = {'id': 1, 'name': 'Shared Game', 'game_type': {'id': 0, 'type': 'Main Game'}, 'bundles': [10, 11]}
        con = self._make_capture([(10, b1), (11, b2), (1, game)])
        self.assertEqual(local_bundle_links(con, None, [1]), {})

    def test_webhook_int_external_games_do_not_break_local_bundle_resolution(self):
        bundle = {
            'id': 35132,
            'name': 'LiEat',
            'game_type': {'id': 3, 'type': 'Bundle'},
            'external_games': [
                {'uid': '373770', 'url': 'https://store.steampowered.com/app/373770',
                 'external_game_source': {'name': 'Steam'}},
            ],
        }
        chapter = {
            'id': 57906, 'name': 'LiEat I', 'game_type': {'id': 0, 'type': 'Main Game'},
            'bundles': [{'id': 35132}], 'external_games': [123456],
        }
        con = self._make_capture([(35132, bundle), (57906, chapter)])
        inbox = sqlite3.connect(':memory:')
        inbox.execute('CREATE TABLE observation (endpoint TEXT, native INTEGER, blocked INTEGER, scope TEXT, data TEXT)')
        inbox.execute(
            'INSERT INTO observation VALUES (?, ?, 0, ?, ?)',
            ('games', 35132, 'included', json.dumps({'id': 35132, 'external_games': [999]})),
        )
        links = local_bundle_links(con, inbox, [57906])
        self.assertEqual(links['57906'][0]['steam_app_id'], '373770')


if __name__ == '__main__':
    unittest.main()

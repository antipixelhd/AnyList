"""Steam Community embeds its public schema inside a second JSON document."""
import json
import os
import unittest
from unittest.mock import AsyncMock

os.environ.setdefault('SECRET_KEY', 'groups-test-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')
from core.game_achievement_source import GameAchievementSource, community_groups, icon, ProviderError


def page(groups):
    data = {'appid': 1030300, 'groups': groups}
    query = {'queryKey': ['achievements', 1030300, 'schema_v2'], 'state': {'data': data}}
    payload = {'renderContext': {'queryData': json.dumps({'queries': [query]})}}
    return f'<script type="application/json" id="valve-ssr-data" nonce="fixture">{json.dumps(payload)}</script>'.encode()


class CommunityTests(unittest.IsolatedAsyncioTestCase):
    async def test_steam_order_ties_and_private_groups(self):
        groups = [dict(id=0, name='', achievements=[]),
                  dict(id=9, name='Later', order=2, achievements=[dict(api_name='L')]),
                  dict(id=7, name='Sea of Sorrow', order=0, dlcappid=0, achievements=[dict(api_name='VOYAGER')]),
                  dict(id=2, name='Second', order=0, achievements=[dict(api_name='S')]),
                  dict(id=3, name='Internal', developeronly=True, achievements=[dict(api_name='I')])]
        http = AsyncMock()
        http.request.return_value = page(groups)
        result = await GameAchievementSource(http=http, key='').fetch('1030300', 'groups', None)
        self.assertEqual([(g['id'],g['order'],g['members']) for g in result['groups']],
                         [('7',1,['VOYAGER']),('2',2,['S']),('9',3,['L'])])
        self.assertEqual(community_groups(page(groups[:1]), '1030300'), {'groups': []})
        for body in (b'not a schema', page([]), page(groups+groups)):
            with self.assertRaises(ProviderError):
                community_groups(body, '1030300')
        with self.assertRaises(ProviderError):
            community_groups(page(groups), '10')

    def test_legacy_and_current_icons(self):
        legacy = 'https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/1030300/a.jpg'
        current = 'https://shared.fastly.steamstatic.com/community_assets/images/apps/1030300/a.jpg'
        self.assertEqual(icon(legacy,'1030300'), current)
        self.assertEqual(icon(current,'1030300'), current)
        self.assertIsNone(icon(legacy,'10'))

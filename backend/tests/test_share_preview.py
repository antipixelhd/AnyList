import asyncio
import os
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault('SECRET_KEY', 'share-tests-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

from fastapi import HTTPException
from PIL import Image
from core import share_preview as preview
from core.share_cards import render_card


class ShareProjectionTests(unittest.TestCase):
    def test_target_is_an_identity_not_a_proxy_url(self):
        self.assertEqual(preview.target('/user/alex/stats'), ('profile', 'alex'))
        self.assertEqual(preview.target('/user/alex/stats/games'), ('game_statistics', 'alex'))
        self.assertEqual(preview.target('/actors/tmdb%3A42'), ('actor', 'tmdb:42'))
        self.assertEqual(preview.target('/studio/42'), ('studio', 'tmdb:42'))
        self.assertEqual(preview.target('/actors/catalogue:42?media_type=game'), ('game_actor', 'catalogue:42'))
        for path in ['/title/2147483648', '/title/1?token=x', '//evil.test', '/user/a%2fb', '/actors/0',
                     '/title/1?media_type=game', '/actors/42?media_type=game&list_scope=in']:
            with self.assertRaises(HTTPException):
                preview.target(path)

    def test_age_uses_birthday_and_death_date(self):
        self.assertEqual(preview.age('1980-12-31', '2020-01-01'), 39)
        self.assertIsNone(preview.age('nonsense'))
        self.assertIsNone(preview.age('2999-01-01'))

    def test_media_has_imdb_not_personal_or_tmdb_score(self):
        card = preview.media_card({'type':'movie', 'title':'Film', 'year':'2025', 'runtime':125,
            'imdb_score':8.1, 'tmdb_score':9, 'entry':{'score':2}, 'overview':'SECRET', 'genres':['Drama']})
        self.assertEqual(card['stats'], [{'value':'8.1', 'label':'IMDb'}])
        self.assertIn('2h 5m', card['eyebrow'])
        self.assertNotIn('SECRET', str(card))
        self.assertEqual(preview.media_card({'type':'movie','title':'Film'})['stats'], [])

    def test_profile_uses_combined_watch_time_without_theme(self):
        user = SimpleNamespace(username='alex', display_name='Alex', profile=SimpleNamespace(background_url='https://example.com/banner.jpg', profile_color='red'))
        card = preview.profile_card(user, {'formats':[{'key':'movie','titles':123}, {'key':'series','titles':45}], 'totals':{'watch_days':25.75}})
        self.assertEqual(card['stats'], [{'value':'123','label':'Movies watched'}, {'value':'45','label':'Series watched'}, {'value':'25.8','label':'Days watched'}])
        self.assertNotIn('profile_color', card)
        self.assertEqual(preview.profile_card(user, None)['stats'], [])

    def test_profile_card_adapts_screen_games_and_empty_states(self):
        user = SimpleNamespace(id=7, username='alex', display_name='Alex',
            profile=SimpleNamespace(background_url='https://example.com/banner.jpg', background_crop={'x': 20, 'y': 80}))
        overview = {'formats': [{'key': 'movie', 'titles': 40}, {'key': 'series', 'titles': 11}], 'totals': {'watch_days': 91.3}}
        games = [{'value': '24', 'label': 'Games completed'}, {'value': '412', 'label': 'Hours played'}]

        both = preview.profile_card(user, overview, games)
        self.assertEqual(both['stat_groups'], [
            [{'value': '40', 'label': 'Movies'}, {'value': '11', 'label': 'Series'}, {'value': '91.3', 'label': 'Days watched'}],
            games,
        ])
        self.assertEqual(preview.description(both), '@alex · 40 Movies · 11 Series · 91.3 Days watched · 24 Games completed · 412 Hours played')

        games_only = preview.profile_card(user, {'formats': [], 'totals': {'watch_days': 0}}, games)
        self.assertEqual(games_only['stat_groups'], [games])
        self.assertEqual(preview.description(games_only), '@alex · 24 Games completed · 412 Hours played')

        movies_only = preview.profile_card(user, {'formats': [{'key': 'movie', 'titles': 5}, {'key': 'series', 'titles': 0}], 'totals': {'watch_days': 0.5}}, [])
        self.assertEqual(movies_only['stat_groups'], [[{'value': '5', 'label': 'Movies watched'}, {'value': '0.5', 'label': 'Days watched'}]])

        empty = preview.profile_card(user, {'formats': [], 'totals': {'watch_days': 0}}, [])
        self.assertEqual(empty['stat_groups'], [])
        self.assertEqual(empty['stats'], [])
        self.assertEqual(preview.description(empty), '@alex')

    def test_card_revision_is_profile_only_and_tracks_changes(self):
        self.assertIsNone(preview.card_revision({'kind': 'media', 'title': 'Film'}))
        user = SimpleNamespace(id=7, username='alex', display_name='Alex',
            profile=SimpleNamespace(background_url='https://example.com/a.jpg', background_crop={'x': 50, 'y': 50}))
        base = preview.profile_card(user, None, [])
        rev_a = preview.card_revision(base)
        self.assertTrue(rev_a.startswith(preview.PROFILE_CARD_REVISION + '-'))
        self.assertEqual(rev_a, preview.card_revision(dict(base)))

        for mutation in [
            {'title': 'Alex Updated'},
            {'avatar_revision': 12345},
            {'background_revision': 67890},
            {'background_crop': {'x': 10, 'y': 90}},
            {'stats': [{'value': '1', 'label': 'Games'}]},
        ]:
            self.assertNotEqual(rev_a, preview.card_revision({**base, **mutation}))

    def test_profile_card_renders_empty_bottom_and_crop_and_two_groups(self):
        user = SimpleNamespace(id=7, username='alex', display_name='Alex', profile=None)
        empty = preview.profile_card(user, None, [])
        empty_jpeg = render_card(empty)
        with Image.open(BytesIO(empty_jpeg)) as img:
            self.assertEqual(img.size, (1200, 630))
            # Bottom panel to the right of avatar stays uniform #1c2938 (28, 41, 56).
            pixel = img.getpixel((500, 520))
            self.assertTrue(all(abs(a - b) <= 3 for a, b in zip(pixel, (28, 41, 56))))

        backdrop_img = Image.new('RGB', (1200, 1200))
        for y in range(1200):
            color = (220, 40, 40) if y < 600 else (40, 220, 40)
            for x in range(1200):
                backdrop_img.putpixel((x, y), color)
        buf = BytesIO()
        backdrop_img.save(buf, format='PNG')
        raw_backdrop = buf.getvalue()

        top_crop = render_card({**empty, 'background_crop': {'x': 50, 'y': 0}}, background=raw_backdrop)
        bot_crop = render_card({**empty, 'background_crop': {'x': 50, 'y': 100}}, background=raw_backdrop)
        self.assertNotEqual(top_crop, bot_crop)

        full = preview.profile_card(user,
            {'formats': [{'key': 'movie', 'titles': 40}, {'key': 'series', 'titles': 11}], 'totals': {'watch_days': 91.3}},
            [{'value': '24', 'label': 'Games completed'}, {'value': '412', 'label': 'Hours played'}])
        full_jpeg = render_card(full)
        with Image.open(BytesIO(full_jpeg)) as img:
            self.assertEqual(img.size, (1200, 630))

    def test_media_creators_exclude_specialist_director_jobs(self):
        people=[{'name':role,'kind':'staff','roles':[role]} for role in
                ('Director of Photography','Casting Director','Art Director','Director','Creator','Author','Developer','Showrunner','Head Writer')]
        people.append({'name':'Cast member','kind':'actor','roles':['Director']})
        card=preview.media_card({'type':'movie','title':'Fixture','people':people})
        self.assertEqual(card['subtitle'],'Director, Creator, Author, Developer, Showrunner, Head Writer')

    def test_long_titles_and_missing_or_bad_images_still_render_small_jpeg(self):
        for kind in ['media', 'profile', 'actor', 'studio']:
            result = render_card({'kind':kind, 'title':'Very long title <>& ' * 30, 'eyebrow':'Metadata ' * 30,
                'subtitle':'Director ' * 30, 'genres':['Action', 'Science Fiction', 'Drama'],
                'stats':[{'value':'8.1','label':'IMDb'}]}, b'not an image', b'bad')
            self.assertLess(len(result), 300_000)
            with Image.open(BytesIO(result)) as image:
                self.assertEqual(image.size, (1200,630))
                self.assertEqual(image.format, 'JPEG')


class ShareAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        preview._images.clear()

    async def test_game_statistics_preview_is_denied_before_database_or_cache_reads(self):
        with self.assertRaises(HTTPException) as denied:
            await preview.card_data(None,'/user/alex/stats/games')
        self.assertEqual(denied.exception.status_code,403)

    async def test_private_and_local_images_are_never_requested(self):
        with patch('core.share_preview.httpx.AsyncClient') as client:
            for url in ['http://example.com/x.jpg', 'https://user:pass@example.com/x', 'https://example.com:8443/x']:
                self.assertIsNone(await preview.fetch_image(url))
            loop = asyncio.get_running_loop()
            with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=[(0,0,0,'',('127.0.0.1',443))])):
                self.assertIsNone(await preview.fetch_image('https://example.com/x'))
            client.assert_not_called()

    async def test_game_backdrop_prefers_the_small_hero_and_tries_the_scene_only_on_failure(self):
        hero = 'https://cdn2.steamgriddb.com/hero/d1fcdf15cb97c47d0ed1e1e10773ae36.png'
        thumb = 'https://cdn2.steamgriddb.com/hero_thumb/d1fcdf15cb97c47d0ed1e1e10773ae36.jpg'
        scene = 'https://images.igdb.com/igdb/image/upload/t_1080p/ar1481.jpg'
        artwork = {'backdrop': hero, 'backdrop_mobile': hero, 'ranked_scene': scene.replace('t_1080p', 't_thumb')}
        card = preview.game_card({'title': 'Game with known art', **artwork})
        self.assertEqual(card['background'], thumb)
        self.assertEqual(card['background_fallback'], scene)

        for thumbnail in ('available', 'missing', 'stalled'):
            async def fetch(url):
                if url == thumb:
                    if thumbnail == 'stalled':
                        await asyncio.Event().wait()
                    return b'thumb' if thumbnail == 'available' else None
                return b'scene' if url == scene else None

            preview._images.clear()
            with (patch.object(preview, 'fetch_image', AsyncMock(side_effect=fetch)) as read,
                  patch.object(preview, 'render_card', return_value=b'jpeg') as render,
                  patch.object(preview, '_PRIMARY_BACKGROUND_TIMEOUT', .05)):
                await preview.image_bytes(card)
                await preview.image_bytes(card)
                render.assert_called_once_with(card, None, b'thumb' if thumbnail == 'available' else b'scene')
                self.assertEqual(read.await_count, 2 if thumbnail == 'available' else 3)
                self.assertFalse(any(call.args == (hero,) for call in read.await_args_list))

        hero_only = preview.game_card({'title': 'No scene', 'backdrop': hero})
        self.assertNotIn('background_fallback', hero_only)

    async def test_concurrent_images_share_one_render_and_cache(self):
        card = {'kind':'media','title':'Film'}
        with patch.object(preview, 'fetch_image', AsyncMock(return_value=None)), patch.object(preview, 'render_card', return_value=b'jpeg') as render:
            self.assertEqual(await asyncio.gather(preview.image_bytes(card), preview.image_bytes(card)), [b'jpeg',b'jpeg'])
            self.assertEqual(await preview.image_bytes(card), b'jpeg')
            self.assertEqual(render.call_count, 1)

    async def test_cache_is_bounded(self):
        with patch.object(preview, 'MAX_IMAGES', 2), patch.object(preview, 'fetch_image', AsyncMock(return_value=None)), patch.object(preview, 'render_card', return_value=b'jpeg'):
            for title in ['A','B','C']:
                await preview.image_bytes({'kind':'media','title':title})
            self.assertEqual(len(preview._images), 2)

    async def test_invalidate_profile_share_cache_evicts_only_target_user(self):
        with patch.object(preview, 'fetch_image', AsyncMock(return_value=None)), patch.object(preview, 'render_card', return_value=b'jpeg'):
            await preview.image_bytes({'kind': 'profile', 'title': 'A', 'profile_user_id': 1})
            await preview.image_bytes({'kind': 'profile', 'title': 'B', 'profile_user_id': 2})
            await preview.image_bytes({'kind': 'media', 'title': 'M'})
            self.assertEqual(len(preview._images), 3)
            preview.invalidate_profile_share_cache(1)
            self.assertEqual(len(preview._images), 2)
            self.assertNotIn(1, preview._image_owners.values())
            self.assertIn(2, preview._image_owners.values())

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import update

from core.game_metacritic import GameMetacritic, KIND, freshness, observation, published_review
from core.game_ratings import view
from core.game_source_cache import GameSourceCache, utcnow
from core.media_details import game_source_links
from models.catalogue import CatalogueEntity, CatalogueIdentity, GameRelease, MetadataSnapshot
from models.game_runner import GameMapperInterest
import test_statistics_pg as fixture


def binding(**values):
    return {key: {'value': value} for key, value in {'item': 'Q1', 'slug': 'example-game', **values}.items()}


class MetacriticObservationTests(unittest.TestCase):
    def test_only_one_identity_and_unambiguous_referenced_score(self):
        primary = 'https://www.metacritic.com/game/example-game/'
        valid = binding(score='91/100', reference=primary + 'critic-reviews/?platform=playstation-5', at='2026-10-01')
        unrelated = binding(score='97/100', reference='https://www.metacritic.com/game/other-game/')
        mismatched_path = binding(score='96/100', reference=primary + '../other-game/', at='2026-10-02')
        self.assertEqual(observation([valid, unrelated, mismatched_path])['score'], 91)
        self.assertEqual(freshness(observation([valid])).days, 1)
        self.assertEqual(freshness(observation([binding()])).days, 1)
        self.assertEqual(observation([binding(), binding(item='Q2')]), {})

    def test_platform_preference_precedes_date_and_score(self):
        primary = 'https://www.metacritic.com/game/example-game/critic-reviews/?platform='
        xbox = binding(score='99/100', reference=primary + 'xbox-series-x', at='2026-10-10')
        ps5 = binding(score='91/100', reference=primary + 'playstation-5', at='2026-10-01')
        pc = binding(score='85/100', referenceId='game/example-game/critic-reviews/?platform=pc', at='2026-09-01')
        switch = binding(score='100/100', reference=primary + 'nintendo-switch', at='2026-10-11')
        self.assertIsNone(observation([switch])['score'])
        self.assertEqual(observation([xbox])['platform'], 'Xbox')
        self.assertEqual(observation([xbox, ps5])['score'], 91)
        result = observation([xbox, ps5, pc])
        self.assertEqual((result['score'], result['platform'], freshness(result).days), (85, 'PC', 30))


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class MetacriticReleaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.StatisticsDatabaseTests.asyncSetUp(self)

    async def asyncTearDown(self):
        await fixture.StatisticsDatabaseTests.asyncTearDown(self)

    async def test_recent_interested_console_game_publishes_link_and_score_once(self):
        stamp = utcnow()
        async with self.Session.begin() as db:
            game = CatalogueEntity(kind='game', name='Example game',
                attributes={'igdb_id': 123, 'igdb_slug': 'example-game', 'game_class': 'game',
                            'release_date': stamp.date().isoformat(), 'release_date_precision': 'day'})
            db.add(game)
            await db.flush()
            game_id = game.id
            db.add(CatalogueIdentity(namespace='igdb.game', external_id='123', entity_id=game_id, source='igdb'))
            db.add(GameMapperInterest(source='view:test', game='123', category=2,
                                      expires_at=stamp + freshness({})))
        link = 'https://www.metacritic.com/game/example-game/'
        request = AsyncMock(side_effect=[
            {'results': {'bindings': [binding()]}},
            {'results': {'bindings': [binding(score='91/100', reference=link + '?platform=playstation-5')]}},
            {'results': {'bindings': [binding(score='85/100', reference=link + '?platform=pc')]}},
            {'results': {'bindings': [binding(), binding(item='Q2')]}},
        ])
        service = GameMetacritic(self.Session, SimpleNamespace(request=request, cache=GameSourceCache(self.Session)))
        await service.tick()
        await service.tick()
        request.assert_awaited_once()
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, game_id)
            self.assertIsNone(published_review(work)['score'])
            sources = game_source_links(work,
                [{'name': 'Metacritic', 'url': 'https://www.metacritic.com/game/other-game/'}], [])
            self.assertEqual([source['url'] for source in sources if source['name'] == 'Metacritic'], [link])
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.kind == KIND)
                             .values(expires_at=stamp))
        await service.tick()
        await service.tick()
        self.assertEqual(request.await_count, 2)
        async with self.Session() as db:
            work = await db.get(CatalogueEntity, game_id)
            self.assertEqual(published_review(work)['score'], 91)
            self.assertEqual(game_source_links(work, [], [])[0], {'name': 'Metacritic', 'url': link})
            ratings = await view(db, work, store=(work, None), identities=[])
            self.assertEqual(ratings['ratings']['critic']['score'], 91)
        async with self.Session.begin() as db:
            work = await db.get(CatalogueEntity, game_id)
            work.attributes = {**work.attributes, 'release_date': '2000-01-01'}
            pc = CatalogueEntity(kind='release', name='PC release', attributes={'release_date_precision': 'day'})
            db.add(pc)
            await db.flush()
            db.add(GameRelease(entity_id=pc.id, work_id=game_id, platform_namespace='igdb.platform',
                               platform_id='6', release_date=stamp.date().isoformat()))
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.kind == KIND)
                             .values(expires_at=stamp))
        await service.tick()
        async with self.Session() as db:
            work = await db.get(CatalogueEntity, game_id)
            self.assertEqual(published_review(work)['platform'], 'PC')
            self.assertEqual(published_review(work)['score'], 85)
        async with self.Session.begin() as db:
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.kind == KIND)
                             .values(expires_at=stamp))
        await service.tick()
        async with self.Session() as db:
            work = await db.get(CatalogueEntity, game_id)
            self.assertEqual(published_review(work), {})

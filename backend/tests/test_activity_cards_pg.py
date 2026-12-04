"""Verify the shared activity projection using a migrated disposable database."""

import os
import unittest
from datetime import date, datetime, timedelta

from sqlalchemy import text

from core import activity_cards, tracking_projection
from models.catalogue import CatalogueEntity
from models.games import GameActivity
from models.tracking import TrackingActivity
import test_tracking_api as fixture


@unittest.skipUnless(os.getenv('TRACKING_TEST_DATABASE_URL'), 'Requires disposable PostgreSQL')
class ActivityCardsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.TrackingApiTests.asyncSetUp(self)

    async def asyncTearDown(self):
        await fixture.TrackingApiTests.asyncTearDown(self)

    async def cards(self):
        return (await self.db.execute(text("""
            SELECT card_id, kind, sort_at, status, score, payload FROM activity_cards
            WHERE author_id = :author ORDER BY sort_at DESC, card_id DESC
        """), {'author': self.owner.id})).mappings().all()

    async def drain(self, today=None):
        for job in await activity_cards.pending(self.db, today=today):
            await activity_cards.reconcile(self.db, job, today=today)

    async def test_history_and_live_writes_reconcile_same_cards(self):
        initial = datetime(2026, 5, 6, 12)
        older = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, created_at=initial,
                                 status='completed', payload={'status_changed': True})
        newer = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, created_at=initial+timedelta(hours=1),
                                 status='completed', score=8, payload={'rating_changed': True})
        # A game may have the same numeric title ID as a screen work.
        game = CatalogueEntity(id=self.movie.id, kind='game', name='Fixture Game')
        self.db.add_all([older, newer, game])
        await self.db.flush()
        self.db.add(GameActivity(user_id=self.owner.id, work_id=game.id, created_at=initial, status='playing',
                                 payload={'status_changed': True, 'status_start': 'private'}))
        await self.db.flush()
        await self.db.execute(text('DELETE FROM activity_card_jobs'))

        self.assertTrue(await activity_cards.scan_history(self.db, 'screen', limit=1))
        captured = (await activity_cards.pending(self.db))[0]
        # Edit a group while its other row is still waiting for the backfill.
        newer.score = 9
        await self.db.flush()
        self.assertFalse(await activity_cards.reconcile(self.db, captured))
        self.assertTrue(await activity_cards.scan_history(self.db, 'screen', limit=1))
        self.assertFalse(await activity_cards.scan_history(self.db, 'screen', limit=1))
        self.assertTrue(await activity_cards.scan_history(self.db, 'game', limit=1))
        await self.drain()
        screen, game_card = await self.cards()
        expected = tracking_projection.activity_data([(newer, self.movie), (older, self.movie)])[0]
        self.assertEqual((screen['card_id'], screen['payload'], screen['score']),
                         (expected['key'], expected['payload'], 9))
        self.assertEqual(game_card['kind'], 'game')
        self.assertEqual(game_card['payload'], {'status_changed': True})

        # A move replaces both group results and a delete removes the old card.
        newer.created_at = initial + timedelta(days=1)
        await self.db.flush()
        await self.drain()
        self.assertEqual([card['kind'] for card in await self.cards()].count('movie'), 2)
        await self.db.delete(older)
        await self.db.delete(newer)
        await self.db.flush()
        await self.drain()
        self.assertEqual([card['kind'] for card in await self.cards()], ['game'])
        self.assertEqual(await activity_cards.pending(self.db), [])

    async def test_release_boundary_and_catalogue_correction_reconcile_without_activity_write(self):
        before = date(2026, 5, 6)
        after = date(2026, 5, 7)
        self.show.tmdb_data = {'seasons': [{'season_number': 2, 'air_date': after.isoformat()}]}
        self.db.add(TrackingActivity(user_id=self.owner.id, media_id=self.show.id, created_at=datetime(2026, 5, 5),
            status='completed', payload={'series_completed': True, 'status_changed': True,
                                         'season_completion_id': 'season-one', 'finished_seasons': [1]}))
        await self.db.flush()
        await self.drain(before)
        original, = await self.cards()
        self.assertEqual(original['status'], 'completed')
        self.assertEqual(await activity_cards.pending(self.db, today=before), [])
        await self.drain(after)
        changed, = await self.cards()
        self.assertEqual(changed['card_id'], original['card_id'])
        self.assertFalse(changed['payload']['series_completed'])
        self.assertFalse(changed['payload']['status_changed'])

        self.show.tmdb_data = {'seasons': [{'season_number': 2, 'air_date': '2026-06-07'}]}
        await self.db.flush()
        await self.drain(after)
        corrected, = await self.cards()
        self.assertTrue(corrected['payload']['series_completed'])

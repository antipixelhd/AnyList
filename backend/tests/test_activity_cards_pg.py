"""Verify the shared activity projection using a migrated disposable database."""

import asyncio
import os
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from core import activity_cards, activity_feed, tracking_projection
from core.security import create_session_token
from models import Follow, GlobalSettings, Media, User, UserProfileData
from models.base import MediaType, PrivacyLevel
from models.catalogue import CatalogueEntity, CatalogueRelationship
from models.games import GameActivity, GameChildState, GameEntry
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
        jobs = await activity_cards.pending(self.db, today=today)
        if jobs:
            await activity_cards._reconcile_batch(self.db, [dict(job) for job in jobs], today or date.today())

    async def friend_profile(self):
        return (await self.db.scalars(select(UserProfileData).where(UserProfileData.user_id == self.friend.id))).one()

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
        game_job = next(job for job in await activity_cards.pending(self.db) if job['domain'] == 'game')
        self.assertEqual(await activity_cards._reconcile_batch(self.db, [dict(captured), dict(game_job)], date.today()), 1)
        self.assertEqual([card['kind'] for card in await self.cards()], ['game'])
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

    async def test_worker_retries_a_bad_window_without_delaying_other_authors(self):
        source = TrackingActivity(user_id=self.owner.id, media_id=self.movie.id, status='completed',
            payload={'status_changed': True, 'completion_batch_date': 'invalid'})
        valid = TrackingActivity(user_id=self.friend.id, media_id=self.movie.id, status='completed',
            payload={'status_changed': True})
        self.db.add_all([source, valid])
        await self.db.commit()
        factory = async_sessionmaker(self.connection, expire_on_commit=False, join_transaction_mode='create_savepoint')
        with self.assertLogs('core.activity_cards', level='ERROR'):
            await activity_cards.run_batch(factory, set())
        authors = (await self.db.execute(text('SELECT author_id FROM activity_cards'))).scalars().all()
        self.assertEqual(authors, [self.friend.id])
        self.assertEqual(await activity_cards.pending(self.db), [])
        self.assertEqual(await self.db.scalar(text('SELECT count(*) FROM activity_card_jobs WHERE retry_at IS NOT NULL')), 1)
        source.payload = {'status_changed': True}
        await self.db.commit()
        await activity_cards.run_batch(factory, set())
        self.assertEqual(await self.db.scalar(text('SELECT count(*) FROM activity_cards')), 2)

    async def test_worker_leaves_locked_editor_receipt_and_publishes_other_author(self):
        factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with factory.begin() as db:
            actors = [User(username=name, email=f'{name}@example.test', api_key=name)
                      for name in ('activity-locked-editor', 'activity-unlocked-editor')]
            movie = Media(media_type=MediaType.movie, title='Concurrent activity fixture')
            db.add_all([*actors, movie])
            await db.flush()
            ids = [actor.id for actor in actors]
            db.add_all([TrackingActivity(user_id=actor, media_id=movie.id, status='completed',
                                         payload={'status_changed': True}) for actor in ids])
        try:
            async with factory.begin() as editor:
                await editor.scalar(select(User.id).where(User.id == ids[0]).with_for_update())
                await asyncio.wait_for(activity_cards.run_batch(factory, set()), timeout=3)
                async with factory() as db:
                    self.assertEqual((await db.execute(text('SELECT author_id FROM activity_cards'))).scalars().all(), ids[1:])
                    self.assertEqual([job['author_id'] for job in await activity_cards.pending(db)], ids[:1])
            await activity_cards.run_batch(factory, set())
            async with factory() as db:
                self.assertEqual(await db.scalar(text('SELECT count(*) FROM activity_cards')), 2)
        finally:
            async with factory.begin() as db:
                await db.execute(delete(User).where(User.id.in_(ids)))
                await db.execute(delete(Media).where(Media.id == movie.id))
                await db.execute(text('DELETE FROM activity_card_jobs WHERE author_id = ANY(:ids)'), {'ids': ids})

    async def test_combined_home_uses_current_privacy_and_domain_approval_with_sparse_history(self):
        remote = await self.friend_profile()
        remote.privacy_level = PrivacyLevel.public
        self.owner.games_access = True
        self.db.add(Follow(follower_id=self.owner.id, following_id=self.friend.id))
        anime = Media(media_type=MediaType.movie, title='Fixture anime',
                      tmdb_data={'genres': [{'name': 'aNIMATION'}], 'production_countries': [{'iso_3166_1': 'jp'}]})
        game = CatalogueEntity(kind='game', name='Fixture game', attributes={'game_class': 'game'})
        self.db.add_all([anime, game])
        flags = await self.db.get(GlobalSettings, 1)
        flags.show_anime = False
        await self.db.flush()
        self.db.add_all([GameEntry(user_id=self.friend.id, work_id=game.id),
                         GameEntry(user_id=self.owner.id, work_id=game.id)])
        for author, work, day in ((self.friend, self.movie, 1), (self.friend, anime, 2), (self.owner, self.movie, 3)):
            self.db.add(TrackingActivity(user_id=author.id, media_id=work.id, status='completed',
                created_at=datetime(2000, 1, day), payload={'status_changed': True, 'notes': 'Private',
                                                          'watched_start_ids': [1, 2, 3]}))
        self.db.add(GameActivity(user_id=self.friend.id, work_id=game.id, status='playing',
                                 created_at=datetime(2000, 1, 1), payload={'status_changed': True}))
        self.db.add(GameActivity(user_id=self.owner.id, work_id=game.id, status='playing',
                                 created_at=datetime(2026, 1, 1), payload={'status_changed': True}))
        await self.db.flush()

        while await activity_cards.scan_history(self.db, 'screen'):
            pass
        while await activity_cards.scan_history(self.db, 'game'):
            pass
        await self.drain()
        path = '/tracking/home/activity'
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.owner)
        with patch.object(activity_cards.settings, 'activity_cards_read_model', True):
            statements = []
            def observe(conn, cursor, statement, params, execution_context, executemany):
                if not statement.startswith(('SAVEPOINT', 'RELEASE SAVEPOINT', 'ROLLBACK TO SAVEPOINT')):
                    statements.append(statement)
            event.listen(self.engine.sync_engine, 'before_cursor_execute', observe)
            try:
                response = await self.client.get(path)
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', observe)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            self.assertEqual(len(statements), 1)
            cards = response.json()['results']
            self.assertEqual({card['media']['type'] for card in cards}, {'movie', 'game'})
            self.assertEqual([card['user_id'] for card in cards], [self.friend.id, self.friend.id])
            movie, = [card for card in cards if card['media']['type'] == 'movie']
            self.assertEqual(movie['payload'], {'status_changed': True, 'rating_changed': False, 'rating_first': False})
            self.assertEqual(set(movie['media']), {'id', 'type', 'title', 'poster'})

            first, second = cards
            result, _ = await activity_feed.read(self.db, viewer_id=self.owner.id, screen=True, games=True,
                limit=1, cursor=(datetime.fromisoformat(first['created_at']), first['key']))
            self.assertEqual([card['key'] for card in result], [second['key']])

            self.owner.games_access = False
            await self.db.flush()
            self.assertEqual([card['media']['type'] for card in (await self.client.get(path)).json()['results']], ['movie'])
            remote.privacy_level = PrivacyLevel.private
            await self.db.flush()
            self.assertEqual((await self.client.get(path)).json()['results'], [])
            self.owner.session_version += 1
            await self.db.flush()
            self.assertEqual((await self.client.get(path)).status_code, 401)

    async def test_unlisted_child_and_nonpublic_game_event_are_ineligible_on_all_read_surfaces(self):
        from routers.games import router

        self.client._transport.app.include_router(router)
        remote = await self.friend_profile()
        remote.privacy_level = PrivacyLevel.public
        self.owner.games_access = True
        self.db.add(Follow(follower_id=self.owner.id, following_id=self.friend.id))
        base = CatalogueEntity(kind='game', name='Listed game', attributes={'game_class': 'game'})
        child = CatalogueEntity(kind='game', name='Listed child', attributes={'game_class': 'expansion'})
        self.db.add_all([base, child])
        await self.db.flush()
        self.db.add(CatalogueRelationship(source_id=child.id, target_id=base.id, relation='expansion', provider='igdb'))
        entry = GameEntry(user_id=self.friend.id, work_id=base.id)
        self.db.add(entry)
        await self.db.flush()
        state = GameChildState(user_id=self.friend.id, work_id=child.id, base_work_id=base.id, base_entry_id=entry.id)
        event_row = GameActivity(user_id=self.friend.id, work_id=child.id, status='completed',
                                 payload={'status_changed': True})
        self.db.add_all([state, GameActivity(user_id=self.friend.id, work_id=base.id, status='playing', payload={}),
                         event_row])
        await self.db.flush()
        while await activity_cards.scan_history(self.db, 'game'):
            pass
        await self.drain()
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.owner)
        profile = f'/tracking/games/users/{self.friend.username}/activity'
        title = f'/tracking/games/works/{child.id}/social'
        home = '/tracking/home/activity?screen=false'
        with patch.object(activity_cards.settings, 'activity_cards_read_model', True):
            for path, field in ((home, 'results'), (profile, 'results'), (title, 'following_activities')):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([card['media']['id'] for card in response.json()[field]], [child.id])
            event_row.payload = {'status_changed': True, 'rating_changed': True}
            event_row.score = 8
            await self.db.flush()
            await self.drain()
            self.assertTrue((await self.client.get(home)).json()['results'][0]['payload']['rating_changed'])
            event_row.payload = {'status_changed': True, 'rating_changed': False}
            event_row.score = 7
            await self.db.flush()
            self.assertEqual((await self.client.get(home)).json()['results'], [])
            await self.drain()
            self.assertFalse((await self.client.get(home)).json()['results'][0]['payload']['rating_changed'])
            state.base_entry_id = None
            await self.db.flush()
            for dirty in (False, True):
                if dirty:
                    event_row.score = 9
                    await self.db.flush()
                for path, field in ((home, 'results'), (profile, 'results'), (title, 'following_activities')):
                    response = await self.client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()[field], [])

    async def test_home_reads_published_windows_during_edits_and_suppresses_removed_or_due_cards(self):
        remote = await self.friend_profile()
        remote.privacy_level = PrivacyLevel.public
        self.db.add(Follow(follower_id=self.owner.id, following_id=self.friend.id))
        writer = self.friend.id
        event_row = TrackingActivity(user_id=writer, media_id=self.movie.id, status='completed',
            created_at=datetime(2026, 1, 2), payload={'status_changed': True, 'rating_changed': True}, score=8)
        another = TrackingActivity(user_id=writer, media_id=self.show.id, status='completed',
            created_at=datetime(2026, 1, 1), payload={'status_changed': True, 'series_completed': True,
            'season_completion_id': 'season-one', 'finished_seasons': [1]})
        self.db.add_all([event_row, another])
        await self.db.flush()
        while await activity_cards.scan_history(self.db, 'screen'):
            pass
        await self.drain()
        self.client.headers['Authorization'] = 'Bearer ' + create_session_token(self.owner)
        path = '/tracking/home/activity?games=false'

        async def home():
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()['results']

        with patch.object(activity_cards.settings, 'activity_cards_read_model', True):
            movie, series = await home()
            event_row.score = 9
            await self.db.flush()
            statements = []
            def observe(conn, cursor, statement, params, execution_context, executemany):
                if not statement.startswith(('SAVEPOINT', 'RELEASE SAVEPOINT', 'ROLLBACK TO SAVEPOINT')):
                    statements.append(statement)
            event.listen(self.engine.sync_engine, 'before_cursor_execute', observe)
            try:
                self.assertEqual(await home(), [movie, series])
            finally:
                event.remove(self.engine.sync_engine, 'before_cursor_execute', observe)
            self.assertEqual(len(statements), 1)
            await self.drain()
            movie, series = await home()
            self.assertEqual(movie['score'], 9)
            event_row.payload = {'status_changed': True, 'rating_changed': False}
            event_row.score = 8
            await self.db.flush()
            self.assertEqual(await home(), [series])
            await self.drain()
            movie, series = await home()
            self.assertFalse(movie['payload']['rating_changed'])

            event_row.created_at += timedelta(days=1)
            await self.db.flush()
            self.assertEqual(await home(), [series])
            await self.drain()
            moved, series = await home()
            self.assertNotEqual(moved['key'], movie['key'])
            # An edit must not bring back a completion whose release receipt
            # already became due before the publisher noticed the boundary.
            await self.db.execute(text("""
                INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group, due_on)
                SELECT 'screen', author_id, subject_id, source_group, DATE '2026-02-01'
                FROM activity_cards WHERE card_id = :key
            """), {'key': series['key']})
            another.score = 7
            await self.db.flush()
            self.assertEqual(await home(), [moved])
            self.show.tmdb_data = {'seasons': [{'season_number': 2, 'air_date': '2026-02-01'}]}
            await self.db.flush()
            self.assertEqual(await home(), [moved])
            await self.drain()
            moved, corrected = await home()
            self.assertFalse(corrected['payload']['series_completed'])
            another.payload = {'status_changed': False, 'episodes_watched': 1, 'position': 'S1E1'}
            await self.db.flush()
            self.assertEqual(await home(), [moved])
            await self.drain()
            moved, corrected = await home()
            self.assertNotIn('finished_seasons', corrected['payload'])
            await self.db.delete(event_row)
            await self.db.flush()
            self.assertEqual(await home(), [corrected])

            await self.db.delete(remote)
            await self.db.flush()
            self.assertEqual(await home(), [])

    async def test_title_summary_keeps_older_milestone_when_full_window_acquires_rating_and_progress(self):
        remote = await self.friend_profile()
        remote.privacy_level = PrivacyLevel.public
        self.db.add(Follow(follower_id=self.owner.id, following_id=self.friend.id))
        old = datetime(2020, 1, 1, 12)
        later = old + timedelta(hours=1)
        start = TrackingActivity(user_id=self.friend.id, media_id=self.show.id, status='watching', created_at=old,
            payload={'status_changed': True, 'started_watching': True})
        progress = TrackingActivity(user_id=self.friend.id, media_id=self.show.id, status='watching', created_at=later,
            score=8, payload={'episodes_watched': 1, 'position': 'S1E1', 'rating_changed': True})
        self.db.add_all([start, progress])
        await self.db.flush()
        path = f'/tracking/title/{self.show.id}/social'
        reference = (await self.client.get(path)).json()
        self.assertEqual(len(reference['following_activities']), 1)
        while await activity_cards.scan_history(self.db, 'screen'):
            pass
        await self.drain()
        with patch.object(activity_cards.settings, 'activity_cards_read_model', True):
            candidate = await self.client.get(path)
            self.assertEqual(candidate.status_code, 200, candidate.text)
            self.assertEqual(candidate.json(), reference)
            self.assertEqual((await self.client.get(f'/tracking/people/{self.owner.username}/overview')).status_code, 200)
            await self.db.delete(start)
            await self.db.flush()
            self.assertEqual((await self.client.get(path)).json()['following_activities'], [])
            await self.drain()
            self.assertEqual((await self.client.get(path)).json()['following_activities'], [])

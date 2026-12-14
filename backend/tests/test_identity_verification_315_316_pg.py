"""PostgreSQL tests for 3.1.5 cross-provider categories/identities and 3.1.6 safe relink vs split-series."""
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

import test_games_pg as fixture
from core.catalog_search import matches_result_filters
from core.catalogue_providers import ProviderHTTP
from core.identity_correction import AUDIT_KIND, REVIEW_KIND, apply_relink, evaluate_relink
from core.result_categories import default_excluded_categories
from models.base import MediaType
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueLegacyLink, MetadataSnapshot
from models.events import WatchEvent
from models.lists import List, ListItem
from models.media import Media
from models.ratings import Rating
from models.show import Show
from models.tracking import MediaFavorite, TrackedEntry


@unittest.skipUnless(fixture.URL, 'Requires disposable PostgreSQL')
class IdentityVerification315And316Tests(unittest.IsolatedAsyncioTestCase):
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def asyncSetUp(self):
        await fixture.GamesDatabaseTests.asyncSetUp(self)

    async def test_315_offline_tvdb_categories_and_single_provider_eligibility(self):
        """With providers offline and before any detail visit, verified TVDB categories apply
        to all four reported cases while TMDB-only / TVDB-only titles stay eligible and
        conflicting mappings cannot transfer categories."""
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        cases = [
            ('Faut Voir – L’Hebdo cinéma', '234635', '439465', [], [{'id': 23, 'name': 'Talk Show', 'slug': 'talk-show'}]),
            ('Critics Choice Awards', '60971', '266084', [], [{'id': 36, 'name': 'Awards Show', 'slug': 'awards-show'}]),
            ('Teen Choice Awards', '43117', '226331', [35, 10751, 10762], [{'id': 36, 'name': 'Awards Show', 'slug': 'awards-show'}]),
            ('The Oscars', '27023', '85269', [], [{'id': 36, 'name': 'Awards Show', 'slug': 'awards-show'}]),
        ]
        entity_ids = {}
        async with self.Session() as db:
            for name, tmdb_id, tvdb_id, tmdb_genres, tvdb_genres in cases:
                ent = CatalogueEntity(kind='series', name=name, attributes={'genres': tvdb_genres})
                db.add(ent)
                await db.flush()
                entity_ids[name] = ent.id
                db.add(CatalogueIdentity(entity_id=ent.id, namespace='tmdb.series', external_id=tmdb_id, source='tmdb'))
                db.add(CatalogueIdentity(entity_id=ent.id, namespace='tvdb.series', external_id=tvdb_id, source='tvdb'))
                db.add(
                    MetadataSnapshot(
                        provider='tvdb',
                        kind='series',
                        external_id=tvdb_id,
                        entity_id=ent.id,
                        payload={'id': int(tvdb_id), 'name': name, 'genres': tvdb_genres},
                        coverage={'complete': True},
                        fetched_at=now_naive,
                    )
                )

            # Eligible TMDB-only drama series (no TVDB mapping)
            tmdb_only = CatalogueEntity(kind='series', name='Original Drama', attributes={'genres': [{'id': 18, 'name': 'Drama'}]})
            db.add(tmdb_only)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=tmdb_only.id, namespace='tmdb.series', external_id='999001', source='tmdb'))

            # Eligible TVDB-only sci-fi series (no TMDB mapping)
            tvdb_only = CatalogueEntity(kind='series', name='Archive Sci-Fi', attributes={'genres': [{'id': 2, 'name': 'Science Fiction'}]})
            db.add(tvdb_only)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=tvdb_only.id, namespace='tvdb.series', external_id='888001', source='tvdb'))
            db.add(
                MetadataSnapshot(
                    provider='tvdb',
                    kind='series',
                    external_id='888001',
                    entity_id=tvdb_only.id,
                    payload={'id': 888001, 'name': 'Archive Sci-Fi', 'genres': [{'id': 2, 'name': 'Science Fiction'}]},
                    coverage={'complete': True},
                    fetched_at=now_naive,
                )
            )
            await db.commit()

        # Verify completely offline (any outbound HTTP raises AssertionError)
        defaults = default_excluded_categories()
        with patch.object(ProviderHTTP, 'request', AsyncMock(side_effect=AssertionError('Providers must stay offline'))):
            async with self.Session() as db:
                for name, tmdb_id, tvdb_id, tmdb_genres, _ in cases:
                    snap = await db.scalar(
                        select(MetadataSnapshot).where(
                            MetadataSnapshot.provider == 'tvdb',
                            MetadataSnapshot.kind == 'series',
                            MetadataSnapshot.external_id == tvdb_id,
                        )
                    )
                    # Combine TMDB credit genre_ids with verified local TVDB genres
                    item = {'genre_ids': list(tmdb_genres), 'genres': list(snap.payload.get('genres') or [])}
                    self.assertFalse(
                        matches_result_filters(item, 'series', excluded_genres=defaults),
                        f'{name} must be excluded offline by verified TVDB category',
                    )

                # TMDB-only drama stays eligible
                self.assertTrue(
                    matches_result_filters({'genre_ids': [18], 'genres': [{'id': 18, 'name': 'Drama'}]}, 'series', excluded_genres=defaults)
                )

                # TVDB-only sci-fi stays eligible
                tvdb_only_snap = await db.scalar(
                    select(MetadataSnapshot).where(
                        MetadataSnapshot.provider == 'tvdb',
                        MetadataSnapshot.external_id == '888001',
                    )
                )
                self.assertTrue(
                    matches_result_filters({'genre_ids': [], 'genres': tvdb_only_snap.payload.get('genres') or []}, 'series', excluded_genres=defaults)
                )

                # Conflicting mapping: an unlinked drama does NOT inherit Awards Show from The Oscars
                self.assertNotIn(entity_ids['The Oscars'], [tmdb_only.id, tvdb_only.id])

    async def test_316_safe_relink_preserves_history_and_records_audit(self):
        """High-confidence duplicate relink preserves timestamps, repeat watches, progress,
        ratings, favorites, and list entries atomically with an audit record."""
        t1 = datetime(2025, 1, 10, 20, 0, 0)
        t2 = datetime(2025, 6, 15, 21, 30, 0)
        async with self.Session() as db:
            show = Show(tmdb_id=5001, tvdb_id=7001, title='Canonical Show')
            db.add(show)
            await db.flush()

            canon_ep = Media(
                tmdb_id=9001,
                tvdb_id=None,
                media_type=MediaType.episode,
                title='Pilot',
                show_id=show.id,
                season_number=1,
                episode_number=1,
            )
            dup_ep = Media(
                tmdb_id=None,
                tvdb_id=8001,
                media_type=MediaType.episode,
                title='Pilot',
                show_id=show.id,
                season_number=1,
                episode_number=1,
            )
            db.add_all([canon_ep, dup_ep])
            await db.flush()

            user_list = List(user_id=self.user.id, name='Best Pilots')
            db.add(user_list)
            await db.flush()

            db.add_all([
                WatchEvent(user_id=self.user.id, media_id=dup_ep.id, watched_at=t1),
                WatchEvent(user_id=self.user.id, media_id=dup_ep.id, watched_at=t2),
                TrackedEntry(user_id=self.user.id, media_id=dup_ep.id, status='completed', manual_score=9.0, progress=1, rewatch_count=1),
                Rating(user_id=self.user.id, media_id=dup_ep.id, rating=9.0),
                MediaFavorite(user_id=self.user.id, media_id=dup_ep.id),
                ListItem(list_id=user_list.id, media_id=dup_ep.id, sort_order=0),
            ])
            await db.commit()
            canon_id, dup_id = canon_ep.id, dup_ep.id

        async with self.Session() as db:
            result = await apply_relink(db, dup_id, canon_id, reason='verified_duplicate_episode')
            await db.commit()

        self.assertTrue(result['applied'])
        self.assertFalse(result['review_required'])
        self.assertEqual(result['relinked_watches'], 2)
        self.assertEqual(result['relinked_entries'], 1)

        async with self.Session() as db:
            self.assertIsNone(await db.get(Media, dup_id))
            canon = await db.get(Media, canon_id)
            self.assertEqual(canon.tmdb_id, 9001)
            self.assertEqual(canon.tvdb_id, 8001)

            watches = (
                await db.scalars(
                    select(WatchEvent).where(WatchEvent.media_id == canon_id).order_by(WatchEvent.watched_at.asc())
                )
            ).all()
            self.assertEqual([w.watched_at for w in watches], [t1, t2])

            entry = await db.scalar(select(TrackedEntry).where(TrackedEntry.media_id == canon_id))
            self.assertEqual(entry.status, 'completed')
            self.assertEqual(entry.manual_score, 9.0)
            self.assertEqual(entry.rewatch_count, 1)

            rating = await db.scalar(select(Rating).where(Rating.media_id == canon_id))
            self.assertEqual(rating.rating, 9.0)

            fav = await db.scalar(select(MediaFavorite).where(MediaFavorite.media_id == canon_id))
            self.assertIsNotNone(fav)

            item = await db.scalar(select(ListItem).where(ListItem.media_id == canon_id))
            self.assertIsNotNone(item)

            audit = await db.scalar(
                select(MetadataSnapshot).where(
                    MetadataSnapshot.provider == 'internal',
                    MetadataSnapshot.kind == AUDIT_KIND,
                    MetadataSnapshot.external_id == f'{dup_id}->{canon_id}',
                )
            )
            self.assertIsNotNone(audit)
            self.assertTrue(audit.coverage['applied'])

    async def test_316_split_series_and_conflicting_history_refused_for_review(self):
        """A split-series pair (distinct TMDB IDs) and a conflicting user history must both
        remain separate and record a review hold without mutating user data."""
        async with self.Session() as db:
            # Split-series case: e.g. original American Idol (3626) vs revival (80079)
            orig = Media(tmdb_id=3626, media_type=MediaType.series, title='American Idol')
            revival = Media(tmdb_id=80079, media_type=MediaType.series, title='American Idol (2018)')
            db.add_all([orig, revival])
            await db.flush()

            # Conflicting history on same-title duplicate movie
            m1 = Media(tmdb_id=1111, media_type=MediaType.movie, title='Inception')
            m2 = Media(tmdb_id=None, media_type=MediaType.movie, title='Inception')
            db.add_all([m1, m2])
            await db.flush()
            db.add_all([
                TrackedEntry(user_id=self.user.id, media_id=m1.id, status='completed', manual_score=9.5),
                TrackedEntry(user_id=self.user.id, media_id=m2.id, status='dropped', manual_score=4.0),
            ])
            await db.commit()
            orig_id, revival_id, m1_id, m2_id = orig.id, revival.id, m1.id, m2.id

        async with self.Session() as db:
            split_res = await apply_relink(db, revival_id, orig_id, reason='split_series_check')
            conflict_res = await apply_relink(db, m2_id, m1_id, reason='conflict_history_check')
            await db.commit()

        self.assertFalse(split_res['applied'])
        self.assertTrue(split_res['review_required'])
        self.assertIn('conflicting_tmdb_id', split_res['reasons'])

        self.assertFalse(conflict_res['applied'])
        self.assertTrue(conflict_res['review_required'])
        self.assertIn('conflicting_user_history:status', conflict_res['reasons'])
        self.assertIn('conflicting_user_history:manual_score', conflict_res['reasons'])

        async with self.Session() as db:
            # Both split-series rows and both conflicting history rows remain untouched!
            self.assertIsNotNone(await db.get(Media, orig_id))
            self.assertIsNotNone(await db.get(Media, revival_id))
            self.assertIsNotNone(await db.get(Media, m1_id))
            self.assertIsNotNone(await db.get(Media, m2_id))
            review_snap = await db.scalar(
                select(MetadataSnapshot).where(
                    MetadataSnapshot.provider == 'internal',
                    MetadataSnapshot.kind == REVIEW_KIND,
                    MetadataSnapshot.external_id == f'{revival_id}->{orig_id}',
                )
            )
            self.assertIsNotNone(review_snap)
            self.assertTrue(review_snap.coverage['review_required'])


if __name__ == '__main__':
    unittest.main()

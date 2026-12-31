"""Real PostgreSQL scheduling, invalidation and API tests in disposable schemas."""

import asyncio
import importlib
import os
import unittest
import uuid
from unittest.mock import AsyncMock, patch
from datetime import datetime, timedelta, timezone

os.environ.setdefault("SECRET_KEY", "statistics-test-only")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core import statistics_snapshots as snapshots
from db import get_db
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user
from models import Base, GlobalSettings, Media, Rating, Show, User, UserProfileData, WatchEvent
from models.base import MediaType, PrivacyLevel
from models.catalogue import CatalogueEntity, CatalogueCredit, CatalogueLegacyLink, CatalogueIdentity
from models.statistics import UserStatsSnapshot, UserStatsState
from models.tracking import TrackedEntry
from routers.tracking import router
from core.statistics_refresh import refresh_account, refresh_status
import pg_template_cache

URL = os.getenv("STATISTICS_TEST_DATABASE_URL") or os.getenv("TRACKING_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "Requires explicit disposable statistics PostgreSQL")
class StatisticsDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_profile_overview_preserves_content_and_live_access(self):
        from core.security import create_session_token
        from models import UserSettings
        from models.tracking import TrackingPreferences
        from routers.auth import router as auth_router

        self.app.include_router(auth_router, prefix='/auth')
        async with self.Session.begin() as db:
            owner = await db.get(User, self.user_id)
            db.add_all([UserSettings(user_id=owner.id), TrackingPreferences(user_id=owner.id)])
            token = create_session_token(owner)
            visitor = User(username='overview-visitor', email='overview-visitor@example.test', api_key='overview-visitor')
            db.add(visitor)
            await db.flush()
            visitor_token = create_session_token(visitor)
        name = self.viewer.username
        path = f'/auth/page-context/profile/{name}'
        original = await self.client.get(f'/tracking/people/{name}/overview')
        self.assertEqual(original.status_code, 200, original.text)

        async def page(path=path, *, auth=token, revision=None):
            params = {'include_notifications': 'false'}
            if revision:
                params['viewer_revision'] = revision
            return await self.client.get(path, params=params, headers={'Authorization': f'Bearer {auth}'})

        combined = await page()
        self.assertEqual(combined.status_code, 200, combined.text)
        self.assertEqual(combined.headers['cache-control'], 'private, no-store')
        self.assertEqual(combined.json()['overview'], {'status_code': 200, 'data': original.json()})
        revision = combined.json()['viewer_revision']
        self.assertTrue(revision)
        reused = (await page(revision=revision)).json()
        self.assertIsNone(reused['preferences'])
        self.assertEqual(reused['overview'], combined.json()['overview'])

        def unexpected_background_work():
            self.fail('Failed Overview should not dispatch background work')

        async def fail_overview(_db, background, *_):
            background.add_task(unexpected_background_work)
            raise RuntimeError('Fixture Overview failure')

        with patch('core.profile_overview.read', side_effect=fail_overview) as read, self.assertLogs('routers.auth'):
            unavailable = await page()
        read.assert_awaited_once()
        self.assertEqual(unavailable.status_code, 200)
        self.assertEqual(unavailable.json()['user']['id'], self.user_id)
        self.assertEqual(unavailable.json()['overview'], {'status_code': 503, 'data': None})

        async with self.Session.begin() as db:
            await db.execute(update(TrackingPreferences).where(TrackingPreferences.user_id == self.user_id)
                             .values(show_movies_series=False))
            await db.execute(update(UserProfileData).where(UserProfileData.user_id == self.user_id)
                             .values(privacy_level=PrivacyLevel.private))
        changed = (await page(revision=revision)).json()
        self.assertFalse(changed['preferences']['show_movies_series'])
        self.assertIsNone(changed['overview']['data']['summaries'])
        self.assertEqual((await page(auth=visitor_token)).json()['overview'], {'status_code': 403, 'data': None})
        missing = await page('/auth/page-context/profile/missing-profile')
        self.assertEqual(missing.json()['overview'], {'status_code': 404, 'data': None})
        async with self.Session.begin() as db:
            await db.execute(update(User).where(User.id == self.user_id).values(session_version=User.session_version + 1))
        self.assertEqual((await page()).status_code, 401)

    async def test_guest_browse_and_screen_lists_follow_the_public_setting(self):
        def migrate(conn):
            with Operations.context(MigrationContext.configure(conn)):
                for name in ('mt108_read_model_foundation', 'mt147_read_model_push_invalidation',
                             'mt116_movie_list_read_model', 'mt117_profile_list_inputs',
                             'mt118_profile_placement_sources', 'mt148_read_model_push_all',
                             'mt134_movie_list_facts', 'mt150_read_model_field_scopes'):
                    importlib.import_module('migrations.versions.' + name).upgrade()
                importlib.import_module('migrations.versions.mt118_profile_placement_sources').activate_capture()

        async with self.engine.begin() as conn:
            await conn.run_sync(migrate)
        username = self.viewer.username
        async with self.Session() as db:
            series = Media(title='Guest series', media_type=MediaType.series, release_date='2020-01-01')
            db.add(series)
            await db.flush()
            db.add(TrackedEntry(user_id=self.user_id, media_id=series.id, status='planning'))
            series_id = series.id
            await db.commit()

        self.viewer = None
        profile = f'/tracking/profile/{username}'
        lists = {'movie': {self.media_id}, 'series': {series_id}, 'all': {self.media_id, series_id}}
        for scope, ids in lists.items():
            response = await self.client.get(f'{profile}/{scope}/list')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            payload = response.json()
            self.assertFalse(payload['profile']['owner'])
            self.assertEqual({row['id'] for row in payload['results']}, ids)
            self.assertTrue(all(not row.get('entry') for row in payload['results']))

        index = await self.client.get(f'{profile}/all/index')
        self.assertEqual(index.status_code, 200, index.text)
        rows = await self.client.get(f'{profile}/all/rows', params=[('ids', series_id)])
        self.assertEqual(rows.status_code, 200, rows.text)
        self.assertEqual([row['id'] for row in rows.json()], [series_id])

        for scope, media_id in [('movie', self.media_id), ('series', series_id)]:
            response = await self.client.get('/tracking/browse', params={
                'media_type': scope, 'source': 'local', 'sort': 'title', 'unfiltered': 'true'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn(media_id, {row['id'] for row in response.json()['results']})

            with patch('core.settings_store.get_server_tmdb_key', return_value=None):
                facets = await self.client.get('/tracking/browse/facets', params={'media_type': scope})
                self.assertEqual(facets.status_code, 200, facets.text)
                self.assertTrue(facets.json()['genres'])
                sections = await self.client.get('/tracking/browse/sections', params={
                    'media_type': scope, 'stream': 'true'})
                self.assertEqual(sections.status_code, 200, sections.text)
                self.assertIn('"section":', sections.text)
                self.assertNotIn('"error":', sections.text)

        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=False))
            await db.commit()
        for route in ('browse', 'browse/facets', 'browse/sections', f'profile/{username}/all/list'):
            response = await self.client.get(f'/tracking/{route}')
            self.assertEqual(response.status_code, 401, response.text)

    async def test_public_series_auto_expansion_uses_the_profile_owners_season_ratings(self):
        async with self.Session() as db:
            titles = [Media(title=f'Rating case {number}', media_type=MediaType.series) for number in range(4)]
            db.add_all(titles)
            await db.flush()
            for number, title in enumerate(titles):
                db.add(TrackedEntry(user_id=self.user_id, media_id=title.id, status='watching',
                    season_scores={'1': 8} if number == 0 else {}))
            db.add_all([Rating(user_id=self.user_id, media_id=titles[1].id, season_number=1,
                              episode_order='tvdb:dvd', rating=7),
                        Rating(user_id=self.user_id, media_id=titles[2].id, season_number=1, rating=0),
                        Rating(user_id=self.user_id, media_id=titles[3].id, season_number=None, rating=9)])
            await db.commit()
            ids = [title.id for title in titles]
        username = self.viewer.username
        owner_page = (await self.client.get(f'/tracking/profile/{username}/series/list')).json()
        self.assertTrue(all('has_season_ratings' not in row for row in owner_page['results']))
        self.viewer = User(id=99999, username='another-viewer')
        public_page = await self.client.get(f'/tracking/profile/{username}/series/list')
        self.assertEqual(public_page.status_code, 200, public_page.text)
        self.assertEqual({row['id']: row['has_season_ratings'] for row in public_page.json()['results']},
                         dict(zip(ids, (True, True, False, False))))
        rows = (await self.client.get(f'/tracking/profile/{username}/all/rows', params=[('ids', value) for value in ids])).json()
        self.assertEqual([row['has_season_ratings'] for row in rows], [True, True, False, False])

    async def test_profile_series_seasons_only_show_progress_and_the_next_season_after_completion(self):
        from core.tracking_metadata import EPISODE_DETAILS_VERSION

        async with self.Session() as db:
            show = Show(title='Four seasons', tmdb_id=923000)
            series = Media(title=show.title, tmdb_id=show.tmdb_id, media_type=MediaType.series, status='Returning Series',
                tmdb_data={'seasons': [dict(season_number=n, episode_count=2, poster_path=f'/s{n}.jpg',
                    air_date=f'202{n}-01-01') for n in range(5)], 'tracking_episode_details_version': EPISODE_DETAILS_VERSION,
                    'tracking_catalogue_refreshed_at': datetime.now(timezone.utc).isoformat()})
            db.add_all([show, series])
            await db.flush()
            episodes = {(season, number): Media(title=f'{season}.{number}', media_type=MediaType.episode,
                show_id=show.id, season_number=season, episode_number=number,
                release_date='2099-01-01' if (season, number) == (2, 2) else '2020-01-01')
                for season in range(4) for number in (1, 2)}
            db.add_all(episodes.values())
            await db.flush()
            media_id = series.id
            db.add_all([TrackedEntry(user_id=self.user_id, media_id=media_id, status='watching', progress=3,
                season_scores={'1': 8, '2': 3}), Rating(user_id=self.user_id, media_id=media_id, season_number=2, rating=0)])
            db.add_all(WatchEvent(user_id=self.user_id, media_id=episodes[key].id, completed=True)
                for key in ((0, 1), (1, 1), (1, 2)))
            episode_two = episodes[2, 1].id
            await db.commit()

        url = f'/tracking/profile/{self.viewer.username}/series/{media_id}/seasons'
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertEqual([(s['number'], s['watched'], s['score'], s['completed'], s['poster']) for s in response.json()['seasons']],
            [(1, 2, 8, True, '/s1.jpg'), (2, 0, None, False, '/s2.jpg')])
        self.assertEqual([s['availability_reason'] for s in response.json()['seasons']], [None, 'airing'])
        async with self.Session() as db:
            db.add(WatchEvent(user_id=self.user_id, media_id=episode_two, completed=True))
            await db.commit()
        self.viewer = None
        seasons = (await self.client.get(url)).json()['seasons']
        self.assertEqual([(s['number'], s['watched'], s['total']) for s in seasons], [(1, 2, 2), (2, 1, 2)])
        async with self.Session() as db:
            await db.execute(update(UserProfileData).where(UserProfileData.user_id == self.user_id)
                .values(privacy_level=PrivacyLevel.private))
            await db.commit()
        self.assertEqual((await self.client.get(url)).status_code, 403)

    async def test_screen_profile_windows_match_complete_membership_and_project_released_progress(self):
        async with self.Session() as db:
            series = Media(title='Later % Series', original_title='Original series name',tagline='A different beginning.', media_type=MediaType.series, release_date='2024-01-01',
                tmdb_data={'genres': [{'name': 'Adventure'}], 'tracking_catalogue_refreshed_at': '2026-01-01',
                    'tracking_catalogue_provider': 'tvdb', 'tracking_episode_ids': [91201, 91202]})
            first = Media(title='Episode 1', media_type=MediaType.episode, tvdb_id=91201,
                season_number=1, episode_number=1, release_date='2024-01-02')
            second = Media(title='Episode 2', media_type=MediaType.episode, tvdb_id=91202,
                season_number=1, episode_number=2, release_date='2024-01-03')
            anime = Media(title='Hidden anime', media_type=MediaType.series,
                tmdb_data={'genres':['Animation'], 'original_language':'ja'})
            db.add_all([series, first, second, anime])
            await db.flush()
            db.add_all([TrackedEntry(user_id=self.user_id,media_id=series.id,status='completed',
                progress=8, rating_mode='average',season_scores={'0':10,'1':6,'2':8},favorite=True,notes='Public note'),
                TrackedEntry(user_id=self.user_id,media_id=anime.id,status='watching'),
                WatchEvent(user_id=self.user_id,media_id=first.id,completed=True,watched_at=datetime(2026,1,1))])
            (await db.get(GlobalSettings,1)).show_anime=False
            ids=(series.id,first.id,anime.id)
            await db.commit()
        root=f'/tracking/profile/{self.viewer.username}'
        first_page=await self.client.get(f'{root}/all/list',params={'limit':1,'sort':'progress'})
        self.assertEqual(first_page.status_code,200,first_page.text)
        self.assertEqual(first_page.json()['total'],2)
        self.assertEqual(len(first_page.json()['results']),1)
        self.assertEqual(first_page.json()['group_counts'],{'completed':2})
        index=(await self.client.get(f'{root}/all/index')).json()
        self.assertTrue(index['complete'])
        self.assertEqual({row[0] for row in index['results']},{self.media_id,ids[0]})
        indexed=next(row for row in index['results'] if row[0]==ids[0])
        self.assertEqual(indexed[3:5],[7,1])
        self.assertNotIn('Public note',str(index))
        filtered=(await self.client.get(f'{root}/all/list',params={'q':'%','genre':'Adventure','year':'2024','favorites':'true'})).json()
        self.assertEqual([entry['id'] for entry in filtered['results']],[ids[0]])
        row=filtered['results'][0]
        self.assertEqual((row['progress'],row['released_episodes'],row['season_position']),(1,2,'S1E1'))
        self.assertEqual(row['progress_positions'],['S1E1','S1E2'])
        self.assertEqual(row['notes'],'Public note')
        self.assertEqual(row['new_episodes'],1)
        params=[('ids',identifier) for identifier in (ids[2],ids[0],ids[1],self.media_id,ids[0])]
        rows=(await self.client.get(f'{root}/all/rows',params=params)).json()
        self.assertEqual([entry['id'] for entry in rows],[ids[0],self.media_id])
        self.assertEqual((rows[0]['original_title'],rows[0]['tagline']),('Original series name','A different beginning.'))
        self.assertEqual((await self.client.get(f'{root}/series/rows',params=params)).json(),[row])
        self.assertEqual((await self.client.get(f'{root}/movie/rows',params=params)).json(),[rows[1]])
        self.assertEqual((await self.client.get(f'{root}/all/rows',params=[('ids',self.media_id)]*101)).status_code,422)
        self.assertEqual((await self.client.get(f'{root}/all/list',params={'limit':101})).status_code,422)
        self.viewer=None
        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=False))
            await db.commit()
        self.assertEqual((await self.client.get(f'{root}/all/index')).status_code,401)

    async def asyncSetUp(self, *, template_key=None, post_migrate=None):
        if not (":55449/catalogue_test" in URL or "/anylist_test" in URL):
            raise RuntimeError("Refusing non-disposable statistics DB")
        from core import read_model_ram
        read_model_ram._doc_cache.clear()
        read_model_ram._stats_cache.clear()

        def _apply_base_schema(conn, schema_name):
            conn.execute(text(f'SET LOCAL search_path TO "{schema_name}"'))
            wanted = [t for t in Base.metadata.sorted_tables if not t.name.startswith("user_stats_") and t.name not in ("stats_metadata_revision", "catalogue_contributor_search", "game_stats_state")]
            Base.metadata.create_all(conn, tables=wanted)
            # This production identity index is created by its data migration,
            # rather than Base.metadata; exercise real episode conflict handling.
            conn.execute(text('CREATE UNIQUE INDEX uq_media_tmdb_type ON media (tmdb_id, media_type) WHERE tmdb_id IS NOT NULL'))
            conn.execute(text("ALTER TABLE catalogue_credits DROP COLUMN character_image_url"))
            conn.execute(text("ALTER TABLE catalogue_credits DROP COLUMN screen_character_id"))
            conn.execute(text("DROP TABLE catalogue_screen_characters"))
            # Existing installations upgrade all revisions in one transaction.
            # Seed an account first so mt039 queues its deferred owner FK check.
            conn.execute(User.__table__.insert().values(
                email="stats@example.org", username="statistics-fixture", api_key="fixture-key"))
            with Operations.context(MigrationContext.configure(conn)):
                importlib.import_module("migrations.versions.mt039_statistics_snapshots").upgrade()
                importlib.import_module("migrations.versions.mt040_statistics_utc_schedule").upgrade()
                importlib.import_module("migrations.versions.mt041_actor_role_artwork").upgrade()
                importlib.import_module("migrations.versions.mt042_screen_characters").upgrade()
                importlib.import_module("migrations.versions.mt050_contributor_search").upgrade()
                importlib.import_module("migrations.versions.mt061_game_contributor_search").upgrade()
                importlib.import_module("migrations.versions.mt064_game_credit_participation").upgrade()
                importlib.import_module("migrations.versions.mt065_person_credit_scope").upgrade()
                importlib.import_module("migrations.versions.mt066_game_statistics").upgrade()
                importlib.import_module("migrations.versions.mt081_game_statistics_totals").upgrade()
                importlib.import_module("migrations.versions.mt093_playable_bundles").upgrade()
                importlib.import_module("migrations.versions.mt095_metadata_revision_shards").upgrade()
            self.assertEqual(conn.scalar(text("SELECT count(*) FROM user_stats_state")), 1)
            self.assertEqual(tuple(conn.execute(text(
                "SELECT condeferrable, condeferred FROM pg_constraint "
                "WHERE conrelid='user_stats_state'::regclass AND conname='fk_stats_active_owner'"
            )).one()), (True, True))

        async def _seed_base_rows(session_factory):
            async with session_factory() as db:
                user = await db.scalar(select(User).where(User.username == "statistics-fixture"))
                db.add(GlobalSettings(id=1, show_anime=True, enable_logged_out_navigation=True))
                await db.flush()
                db.add(UserProfileData(user_id=user.id, privacy_level=PrivacyLevel.public))
                movie = Media(title="Fixture movie", media_type=MediaType.movie, runtime=100, release_date="2020-01-01", tmdb_data={"genres": ["Drama"]})
                db.add(movie)
                await db.flush()
                work = CatalogueEntity(kind="movie", name="Fixture movie", attributes={})
                person = CatalogueEntity(kind="person", name="Fixture Actor", attributes={})
                db.add_all([work, person])
                await db.flush()
                db.add(CatalogueLegacyLink(media_id=movie.id, entity_id=work.id))
                db.add(CatalogueCredit(work_id=work.id, contributor_id=person.id, provider="tvdb", source_key="fixture-role",
                    role="actor", character_label="Fixture Character", character_image_url="https://artworks.thetvdb.com/role.jpg"))
                studio = CatalogueEntity(kind="organization", name="Fixture Studio", image_url="https://example.test/logo.png", description="Independent film studio.", attributes={"origin_country": "US"})
                network = CatalogueEntity(kind="organization", name="Fixture Network", attributes={})
                db.add_all([studio, network])
                await db.flush()
                db.add(CatalogueIdentity(entity_id=studio.id, namespace="tmdb.company", external_id="99", source="tmdb"))
                db.add_all([CatalogueCredit(work_id=work.id, contributor_id=studio.id, provider="tmdb", source_key="company", role="producer"),
                            CatalogueCredit(work_id=work.id, contributor_id=studio.id, provider="tvdb", source_key="company", role="producer"),
                            CatalogueCredit(work_id=work.id, contributor_id=network.id, provider="tmdb", source_key="network", role="broadcaster")])
                db.add(TrackedEntry(user_id=user.id, media_id=movie.id, status="completed", rating_mode="manual", manual_score=8))
                db.add(WatchEvent(user_id=user.id, media_id=movie.id, completed=True, watched_at=datetime(2026, 1, 1)))
                await db.commit()
                return {
                    "user_id": user.id,
                    "media_id": movie.id,
                    "studio_id": studio.id,
                    "network_id": network.id,
                }

        async def _build_base_template(tpl_engine, _meta):
            async with tpl_engine.begin() as conn:
                await conn.run_sync(lambda sync_conn: _apply_base_schema(sync_conn, "statistics_test"))
                precision = await conn.scalars(text("SELECT DISTINCT datetime_precision FROM information_schema.columns WHERE table_schema=current_schema() AND table_name IN ('user_stats_state', 'user_stats_snapshots') AND data_type LIKE 'timestamp%'"))
                self.assertEqual(list(precision), [3])
            tpl_session = async_sessionmaker(tpl_engine, expire_on_commit=False)
            return await _seed_base_rows(tpl_session)

        tpl_db, tpl_meta = await pg_template_cache.ensure_template(
            URL, "stats_base", "statistics_test", _build_base_template
        )
        if tpl_db is not None:
            active_tpl = tpl_db
            if template_key and post_migrate is not None:
                async def _build_derived_template(tpl_engine, parent_meta):
                    async with tpl_engine.begin() as conn:
                        await conn.run_sync(post_migrate)
                    return parent_meta

                derived_db, derived_meta = await pg_template_cache.ensure_template(
                    URL,
                    template_key,
                    "statistics_test",
                    _build_derived_template,
                    parent_key="stats_base",
                )
                if derived_db is not None:
                    active_tpl = derived_db
                    tpl_meta = derived_meta
            self.schema = "statistics_test"
            self.admin = None
            self._cloned_db, self.database_url = await pg_template_cache.clone_from_template(
                URL, active_tpl, template_key or "stats"
            )
            self.engine = create_async_engine(
                self.database_url,
                connect_args={"server_settings": {"search_path": f"{self.schema},public"}},
            )
            self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
            self.user_id = tpl_meta["user_id"]
            self.media_id = tpl_meta["media_id"]
            self.studio_id = tpl_meta["studio_id"]
            self.network_id = tpl_meta["network_id"]
            async with self.Session() as db:
                user = await db.get(User, self.user_id)
        else:
            self._cloned_db = None
            self.database_url = URL
            self.schema = "statistics_test_" + uuid.uuid4().hex
            self.admin = create_async_engine(URL)
            async with self.admin.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            # Runtime queries need public pg_trgm operators, but setup must not see
            # pre-existing public application tables through SQLAlchemy checkfirst.
            self.engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": f'{self.schema},public'}})
            async with self.engine.begin() as conn:
                await conn.run_sync(lambda sync_conn: _apply_base_schema(sync_conn, self.schema))
                precision = await conn.scalars(text("SELECT DISTINCT datetime_precision FROM information_schema.columns WHERE table_schema=current_schema() AND table_name IN ('user_stats_state', 'user_stats_snapshots') AND data_type LIKE 'timestamp%'"))
                self.assertEqual(list(precision), [3])
            self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
            ids = await _seed_base_rows(self.Session)
            if post_migrate is not None:
                async with self.engine.begin() as conn:
                    await conn.run_sync(post_migrate)
            self.user_id = ids["user_id"]
            self.media_id = ids["media_id"]
            self.studio_id = ids["studio_id"]
            self.network_id = ids["network_id"]
            async with self.Session() as db:
                user = await db.get(User, self.user_id)

        app = FastAPI()
        self.app = app
        app.include_router(router, prefix="/tracking")

        async def db_override():
            async with self.Session() as db:
                yield db

        self.viewer = user
        app.dependency_overrides[get_db] = db_override
        app.dependency_overrides[get_optional_user] = lambda: self.viewer
        def authenticated_viewer():
            if self.viewer is None:
                raise HTTPException(401, 'Could not validate credentials')
            return self.viewer
        app.dependency_overrides[get_current_user_or_api_key] = authenticated_viewer
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        if getattr(self, "_cloned_db", None):
            await pg_template_cache.drop_cloned_database(URL, self._cloned_db)
            self._cloned_db = None
        elif getattr(self, "admin", None) is not None:
            async with self.admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
            await self.admin.dispose()

    async def build(self):
        claim = await snapshots.claim_next(self.Session)
        self.assertIsNotNone(claim)
        result = await snapshots.compute(claim, self.Session)
        self.assertTrue(await snapshots.publish(claim, result, self.Session))
        return claim, result

    async def test_manual_refresh_publishes_immediately_before_daily_due(self):
        await self.build()
        previous = await self.state()
        self.assertGreater(previous.next_due_at, snapshots.utcnow())
        async with self.Session() as db:
            await db.execute(update(TrackedEntry).where(TrackedEntry.user_id == self.user_id).values(manual_score=9))
            await db.commit()
        result = await refresh_account(self.user_id, self.Session)
        self.assertEqual(result.status, 'ready')
        self.assertNotEqual(result.generation, previous.active_snapshot_id)
        state = await self.state()
        self.assertFalse(state.dirty)
        self.assertGreater(state.next_due_at, snapshots.utcnow() + timedelta(hours=23))
        async with self.Session() as db:
            payload = (await db.get(UserStatsSnapshot, result.generation)).payload
            self.assertEqual(payload['all']['totals']['mean_score'], 9)
            self.assertEqual(await db.scalar(select(func.count()).select_from(WatchEvent)), 1)

    async def test_manual_refresh_creates_first_statistics_for_owner(self):
        self.app.dependency_overrides[get_current_user] = lambda: self.viewer
        with patch.object(snapshots, 'AsyncSessionLocal', self.Session):
            response = await self.client.post('/tracking/stats/refresh')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'ready')
        overview = await self.client.get('/tracking/profile/statistics-fixture/stats/overview')
        self.assertEqual(overview.json()['generation'], response.json()['generation'])
        self.assertEqual(overview.json()['overview']['totals']['watched_titles'], 1)

    async def test_manual_refresh_and_scheduler_share_one_lease(self):
        started, release = asyncio.Event(), asyncio.Event()
        original = snapshots.compute

        async def paused_compute(claim, factory):
            started.set()
            await release.wait()
            return await original(claim, factory)

        with patch.object(snapshots, 'compute', side_effect=paused_compute) as compute:
            task = asyncio.create_task(refresh_account(self.user_id, self.Session))
            try:
                await asyncio.wait_for(started.wait(), 5)
                self.assertEqual((await refresh_account(self.user_id, self.Session)).status, 'refreshing')
                self.assertEqual((await refresh_status(self.user_id, self.Session)).status, 'refreshing')
                self.assertIsNone(await snapshots.claim_next(self.Session))
                self.assertEqual(compute.call_count, 1)
            finally:
                release.set()
            self.assertEqual((await task).status, 'ready')

    async def test_manual_refresh_failure_retains_last_good_snapshot_and_retries(self):
        await self.build()
        previous = (await self.state()).active_snapshot_id
        with patch.object(snapshots, 'compute', side_effect=RuntimeError('private detail')):
            result = await refresh_account(self.user_id, self.Session)
        self.assertEqual((result.status, result.generation), ('error', previous))
        state = await self.state()
        self.assertIsNone(state.lease_token)
        self.assertGreater(state.next_due_at, snapshots.utcnow())
        self.assertEqual((await refresh_account(self.user_id, self.Session)).status, 'ready')

    async def test_manual_refresh_retries_changed_source_before_publication(self):
        original = snapshots.compute
        calls = 0

        async def change_once(claim, factory):
            nonlocal calls
            result = await original(claim, factory)
            calls += 1
            if calls == 1:
                async with self.Session() as db:
                    await db.execute(update(TrackedEntry).values(manual_score=9))
                    await db.commit()
            return result

        with patch.object(snapshots, 'compute', side_effect=change_once):
            result = await refresh_account(self.user_id, self.Session)
        self.assertEqual((calls, result.status), (2, 'ready'))
        async with self.Session() as db:
            self.assertEqual((await db.get(UserStatsSnapshot, result.generation)).payload['all']['totals']['mean_score'], 9)

    async def test_cancelled_manual_refresh_releases_lease_without_losing_snapshot(self):
        await self.build()
        previous = (await self.state()).active_snapshot_id
        started = asyncio.Event()

        async def pause(claim, factory):
            started.set()
            await asyncio.Event().wait()

        with patch.object(snapshots, 'compute', side_effect=pause):
            task = asyncio.create_task(refresh_account(self.user_id, self.Session))
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        state = await self.state()
        self.assertIsNone(state.lease_token)
        self.assertEqual(state.active_snapshot_id, previous)
        self.assertEqual(state.error_code, 'calculation_failed')

    async def test_manual_refresh_recovers_expired_lease(self):
        async with self.Session() as db:
            await db.execute(update(UserStatsState).where(UserStatsState.user_id == self.user_id).values(
                lease_token=str(uuid.uuid4()), lease_until=snapshots.utcnow() - timedelta(minutes=1)))
            await db.commit()
        self.assertEqual((await refresh_account(self.user_id, self.Session)).status, 'ready')

    async def test_refresh_api_requires_session_and_only_changes_authenticated_account(self):
        self.assertEqual((await self.client.post('/tracking/stats/refresh')).status_code, 401)
        self.assertEqual((await self.client.get('/tracking/stats/refresh')).status_code, 401)
        async with self.Session() as db:
            other = User(email='refresh-other@example.org', username='refresh-other', api_key='refresh-other-key')
            db.add(other)
            await db.commit()
            other_before = await db.get(UserStatsState, other.id)
            before_due = other_before.next_due_at
            viewer = await db.get(User, self.user_id)
        self.app.dependency_overrides[get_current_user] = lambda: viewer
        with patch.object(snapshots, 'AsyncSessionLocal', self.Session):
            response = await self.client.post(f'/tracking/stats/refresh?user_id={other.id}', json={'user_id': other.id})
            status = await self.client.get('/tracking/stats/refresh')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertEqual(response.json()['status'], 'ready')
        self.assertEqual(status.json(), response.json())
        self.assertEqual(set(response.json()), {'status', 'generation', 'computed_at'})
        async with self.Session() as db:
            other_after = await db.get(UserStatsState, other.id)
            self.assertEqual(other_after.next_due_at, before_due)
            self.assertIsNone(other_after.active_snapshot_id)
            self.assertIsNone(other_after.lease_token)
            self.assertEqual((await db.get(UserStatsSnapshot, response.json()['generation'])).user_id, self.user_id)

    async def test_studio_snapshot_and_public_metadata_do_not_expose_personal_data(self):
        await self.build()
        response = await self.client.get('/tracking/profile/statistics-fixture/stats/overview')
        group = response.json()['overview']['studios'][0]
        self.assertEqual((group['label'], group['titles'], group['mean_score'], group['minutes']), ('Fixture Studio', 1, 8, 100))
        self.assertEqual(len(response.json()['overview']['studios']), 1)
        detail = await self.client.get(f'/tracking/studios/catalogue:{self.studio_id}')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['countries'], ['US'])
        self.assertEqual(set(detail.json()), {'key', 'name', 'image', 'description', 'countries'})
        self.assertEqual((await self.client.get('/tracking/studios/tmdb:99')).json()['name'], 'Fixture Studio')
        self.assertEqual((await self.client.get(f'/tracking/studios/catalogue:{self.network_id}')).status_code, 404)
        self.assertEqual((await self.client.get('/tracking/studios/invalid:99')).status_code, 422)
        self.viewer = None
        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=True))
            await db.commit()
        guest = await self.client.get(f'/tracking/studios/catalogue:{self.studio_id}')
        self.assertEqual(guest.status_code, 200, guest.text)
        self.assertEqual(guest.json(), detail.json())
        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=False))
            await db.commit()
        self.assertEqual((await self.client.get(f'/tracking/studios/catalogue:{self.studio_id}')).status_code, 401)

    async def test_legacy_studio_page_uses_saved_company_metadata(self):
        async with self.Session() as db:
            movie = await db.get(Media, self.media_id)
            movie.tmdb_data = {'production_companies': [{'id': 999, 'name': 'Legacy Studio', 'logo_path': '/logo.png', 'origin_country': 'JP'}]}
            await db.commit()
        response = await self.client.get('/tracking/studios/tmdb:999')
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['name'], response.json()['countries']), ('Legacy Studio', ['JP']))
        self.assertEqual(response.json()['image'], 'https://image.tmdb.org/t/p/w185/logo.png')

    async def test_staff_deduplicates_jobs_and_person_page_uses_saved_metadata_and_identity_links(self):
        async with self.Session() as db:
            work_id = await db.scalar(select(CatalogueLegacyLink.entity_id).where(CatalogueLegacyLink.media_id == self.media_id))
            person = CatalogueEntity(kind='person', name='Fixture Director', description='Saved biography.', attributes={'birthday': '1970-01-01', 'place_of_birth': 'Berlin'})
            db.add(person)
            await db.flush()
            db.add(CatalogueIdentity(entity_id=person.id, namespace='tmdb.person', external_id='123', source='tmdb'))
            for job, role in [('Director', 'director'), ('Screenplay', 'writer')]:
                db.add(CatalogueCredit(work_id=work_id, contributor_id=person.id, provider='tmdb', source_key=job, role=role, role_label=job))
            second = Media(title='Other work', media_type=MediaType.movie, tmdb_id=987, release_date='2022-01-01')
            entity = CatalogueEntity(kind='movie', name='Other work', attributes={})
            db.add_all([second, entity])
            await db.flush()
            db.add(CatalogueIdentity(entity_id=entity.id, namespace='tmdb.movie', external_id='987', source='tmdb'))
            db.add(CatalogueCredit(work_id=entity.id, contributor_id=person.id, provider='tmdb', source_key='Other director', role='director', role_label='Director'))
            await db.commit()
            person_id = person.id
        await self.build()
        response = await self.client.get('/tracking/profile/statistics-fixture/stats/overview')
        groups = response.json()['overview']['staff']
        self.assertEqual(len(groups), 1)
        self.assertEqual((groups[0]['titles'], groups[0]['mean_score'], groups[0]['minutes']), (1, 8, 100))
        self.assertEqual(groups[0]['top_titles'][0]['roles'], ['Director', 'Screenplay'])
        detail = await self.client.get(f'/tracking/staff/catalogue%3A{person_id}')
        self.assertEqual(detail.status_code, 200, detail.text)
        data = detail.json()
        self.assertEqual((data['biography'], data['birthday'], data['place_of_birth']), ('Saved biography.', '1970-01-01', 'Berlin'))
        self.assertEqual([w['title'] for w in data['works']], ['Other work', 'Fixture movie'])
        self.assertNotIn('mean_score', data)
        self.assertEqual((await self.client.get('/tracking/staff/tmdb:123')).json()['name'], 'Fixture Director')
        self.assertEqual((await self.client.get(f'/tracking/staff/catalogue:{self.studio_id}')).status_code, 404)
        self.assertEqual((await self.client.get('/tracking/staff/tmdb:9999')).status_code, 404)
        self.assertEqual((await self.client.get('/tracking/staff/catalogue:9999999999')).status_code, 422)
        async with self.Session() as db:
            await db.execute(update(Media).where(Media.id == second.id).values(tmdb_data={'genres': ['Animation'], 'origin_country': ['JP']}))
            await db.execute(update(GlobalSettings).values(show_anime=False))
            await db.commit()
        detail = await self.client.get(f'/tracking/staff/catalogue:{person_id}')
        self.assertEqual([w['title'] for w in detail.json()['works']], ['Fixture movie'])
        self.viewer = None
        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=True))
            await db.commit()
        guest = await self.client.get(f'/tracking/staff/catalogue:{person_id}')
        self.assertEqual(guest.status_code, 200, guest.text)
        self.assertEqual(guest.json(), detail.json())
        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(enable_logged_out_navigation=False))
            await db.commit()
        self.assertEqual((await self.client.get(f'/tracking/staff/catalogue:{person_id}')).status_code, 401)

    async def test_legacy_creator_has_a_person_page_without_person_or_credit_projection(self):
        async with self.Session() as db:
            movie = await db.get(Media, self.media_id)
            movie.tmdb_id = 42
            movie.tmdb_data = {'created_by': [{'id': 456, 'name': 'Legacy Creator', 'profile_path': '/creator.jpg'}]}
            await db.commit()
        detail = await self.client.get('/tracking/staff/tmdb:456')
        self.assertEqual(detail.status_code, 200, detail.text)
        data = detail.json()
        self.assertEqual(data['name'], 'Legacy Creator')
        self.assertEqual(data['roles'], ['Creator'])
        self.assertEqual(data['works'][0]['href'], f'/title/{self.media_id}')
        await self.build()
        response = await self.client.get('/tracking/profile/statistics-fixture/stats/overview')
        self.assertEqual(response.json()['overview']['staff'][0]['label'], 'Legacy Creator')

    async def force_due(self):
        async with self.Session() as db:
            await db.execute(update(UserStatsState).where(UserStatsState.user_id == self.user_id).values(next_due_at=snapshots.utcnow() - timedelta(seconds=1)))
            await db.commit()

    async def state(self):
        async with self.Session() as db:
            return await db.get(UserStatsState, self.user_id)

    async def test_failed_studio_artwork_retries_without_pinning_next_batch(self):
        from core.studio_artwork import backfill_studio_artwork
        async with self.Session() as db:
            studio = await db.get(CatalogueEntity, self.studio_id)
            before = studio.image_url
            with patch('core.studio_artwork.tmdb.get_company_images', AsyncMock(side_effect=RuntimeError('unavailable'))) as fetch:
                result = await backfill_studio_artwork(db, 'fixture-key', limit=1)
                self.assertEqual(result['failed'], 1)
                self.assertEqual((await backfill_studio_artwork(db, 'fixture-key', limit=1))['examined'], 0)
            fetch.assert_awaited_once()
            self.assertEqual(studio.image_url, before)
            self.assertNotIn('studio_artwork_version', studio.attributes)
            self.assertIn('studio_artwork_attempted_at', studio.attributes)

    async def test_actor_batch_skips_unconfigured_provider_before_limit(self):
        from core.actor_backfill import backfill_actors
        from types import SimpleNamespace
        async with self.Session() as db:
            missing = await db.get(Media, self.media_id)
            missing.tmdb_id, missing.tvdb_id = None, 84
            available = Media(title='Recoverable cast', media_type=MediaType.movie, tmdb_id=10)
            db.add(available)
            await db.flush()
            db.add(TrackedEntry(user_id=self.user_id, media_id=available.id))
            await db.commit()
            providers = SimpleNamespace(tmdb_key='fixture-key', tvdb_key=None)
            with patch('core.actor_backfill.fill_screen_credits', AsyncMock(return_value='updated')) as refresh:
                result = await backfill_actors(db, providers, limit=1)
            self.assertEqual((result['examined'], result['updated']), (1,1))
            self.assertNotIn('actor_backfill_attempted_at', missing.tmdb_data or {})
        self.assertEqual(refresh.await_args.args[1].id, available.id)

    async def test_runtime_batch_skips_ineligible_history_before_limit(self):
        from core.runtime_backfill import backfill_history_runtimes
        async with self.Session() as db:
            missing = await db.get(Media, self.media_id)
            missing.runtime, missing.tmdb_id, missing.tvdb_id, missing.tmdb_data = None, None, None, {}
            available = Media(title='Recoverable film', media_type=MediaType.movie, tmdb_id=10)
            db.add(available)
            await db.flush()
            db.add(WatchEvent(user_id=self.user_id, media_id=available.id, completed=True))
            await db.commit()
            with patch('core.runtime_backfill.tmdb.get_movie', AsyncMock(return_value={'id':10, 'runtime':120})) as fetch:
                result = await backfill_history_runtimes(db, 'fixture-key', limit=1)
            self.assertEqual((result['examined'], result['recovered']), (1,1))
            self.assertEqual(available.runtime, 120)
            self.assertNotIn('runtime_backfill_attempted_at', missing.tmdb_data)
        fetch.assert_awaited_once()

    async def test_runtime_backfill_deduplicates_history_and_refreshes_statistics(self):
        from core.runtime_backfill import backfill_history_runtimes
        async with self.Session() as db:
            movie = await db.get(Media, self.media_id)
            movie.runtime, movie.tmdb_id = None, 10
            db.add(WatchEvent(user_id=self.user_id, media_id=movie.id, completed=True, play_count=3))
            unwatched = Media(title="Incomplete watch", media_type=MediaType.movie, tmdb_id=11)
            db.add(unwatched)
            await db.flush()
            db.add(WatchEvent(user_id=self.user_id, media_id=unwatched.id, completed=False))
            await db.commit()
        _, before = await self.build()
        self.assertEqual(before["payload"]["all"]["coverage"]["runtime_missing_plays"], 4)
        async with self.Session() as db:
            with patch("core.runtime_backfill.tmdb.get_movie", AsyncMock(return_value={"id": 10, "runtime": 120})) as fetch:
                result = await backfill_history_runtimes(db, "fixture-key", limit=1)
            fetch.assert_awaited_once()
            self.assertEqual(result["recovered"], 1)
            self.assertIsNone((await db.get(Media, unwatched.id)).runtime)
            events = (await db.scalars(select(WatchEvent).where(WatchEvent.media_id == self.media_id))).all()
            self.assertEqual(sum(e.play_count for e in events), 4)
        await self.force_due()
        _, after = await self.build()
        self.assertGreater(after["metadata_revision"], before["metadata_revision"])
        self.assertEqual(after["payload"]["all"]["coverage"]["runtime_missing_plays"], 0)
        self.assertEqual(after["payload"]["all"]["totals"]["watch_minutes"], 480)

    async def test_planned_runtimes_are_backfilled_without_creating_watch_events(self):
        from core.runtime_backfill import backfill_history_runtimes
        from models.show import Show
        async with self.Session() as db:
            planned = Media(title='Planned film',media_type=MediaType.movie,tmdb_id=22)
            series = Media(title='Planned show',media_type=MediaType.series,tmdb_id=33)
            show = Show(title='Planned show',tmdb_id=33)
            db.add_all([planned,series,show])
            await db.flush()
            db.add_all([TrackedEntry(user_id=self.user_id,media_id=planned.id,status='planning'),
                        TrackedEntry(user_id=self.user_id,media_id=series.id,status='planning')])
            released = Media(title='Released',media_type=MediaType.episode,tmdb_id=44,show_id=show.id,season_number=1,release_date='2020-01-01')
            future = Media(title='Future',media_type=MediaType.episode,tmdb_id=45,show_id=show.id,season_number=1,release_date='2199-01-01')
            db.add_all([released,future])
            await db.commit()
            watched_before = await db.scalar(select(func.count()).select_from(WatchEvent))
            with patch('core.runtime_backfill.tmdb.get_movie',AsyncMock(return_value={'id':22,'runtime':90})), patch(
                'core.runtime_backfill.tmdb.get_season',AsyncMock(return_value={'episodes':[{'id':44,'runtime':30},{'id':45,'runtime':40}]})):
                result = await backfill_history_runtimes(db,'key')
            self.assertEqual(result['recovered'],2)
            self.assertEqual(released.runtime,30)
            self.assertIsNone(future.runtime)
            self.assertEqual(await db.scalar(select(func.count()).select_from(WatchEvent)),watched_before)

    async def test_complete_credit_refresh_removes_obsolete_people_but_partial_preserves_them(self):
        from core.catalogue import ingest_document
        from core.catalogue_normalize import normalize_tmdb
        async with self.Session() as db:
            raw={'id':1234,'title':'Credit film','production_companies':[],
                 'credits':{'cast':[{'id':777,'name':'Old actor','credit_id':'old'}],'crew':[{'id':778,'name':'Director','job':'Director','credit_id':'director'}]}}
            work=await ingest_document(db,normalize_tmdb(raw,'movie'),'tmdb')
            await ingest_document(db,normalize_tmdb({'id':1234,'title':'Credit film','credits':{'cast':[]}},'movie'),'tmdb')
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogueCredit).where(CatalogueCredit.work_id==work.id)),2)
            await ingest_document(db,normalize_tmdb({**raw,'credits':{'cast':[],'crew':raw['credits']['crew']}},'movie'),'tmdb')
            roles=list(await db.scalars(select(CatalogueCredit.role).where(CatalogueCredit.work_id==work.id)))
            self.assertEqual(roles,['director'])

    async def test_movie_runtime_recovers_through_verified_tvdb_catalogue_identity(self):
        from core.runtime_backfill import backfill_history_runtimes
        async with self.Session() as db:
            movie=await db.get(Media,self.media_id)
            movie.tmdb_id=999;movie.runtime=None
            work_id=await db.scalar(select(CatalogueLegacyLink.entity_id).where(CatalogueLegacyLink.media_id==movie.id))
            db.add_all([CatalogueIdentity(entity_id=work_id,namespace='tmdb.movie',external_id='999',source='tmdb'),
                        CatalogueIdentity(entity_id=work_id,namespace='tvdb.movie',external_id='1099',source='tvdb')])
            await db.commit()
            with patch('core.runtime_backfill.tmdb.get_movie',AsyncMock(return_value={'id':999,'runtime':0})), patch(
                'core.runtime_backfill.tvdb.get_movie',AsyncMock(return_value={'id':1099,'runtime':110})) as fetch:
                result=await backfill_history_runtimes(db,'tmdb',tvdb_api_key='tvdb')
            fetch.assert_awaited_once_with(1099,'tvdb')
            self.assertEqual((result['recovered'],movie.runtime),(1,110))

    async def test_first_request_is_pending_and_worker_publishes_all_scopes_together(self):
        response = await self.client.get("/tracking/profile/statistics-fixture/stats/overview")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.json()["status"], "pending")
        self.assertIsNone(response.json()["overview"])
        await self.build()
        generations = set()
        for scope, titles in (("all", 1), ("movie", 1), ("series", 0)):
            r = await self.client.get("/tracking/profile/statistics-fixture/stats/overview", params={"media_type": scope})
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            generations.add(data["generation"])
            self.assertEqual(data["overview"]["totals"]["watched_titles"], titles)
            genres = data["overview"]["genres"]
            if titles:
                self.assertEqual(genres[0]["label"], "Drama")
                self.assertEqual(genres[0]["top_titles"][0]["score"], 8)
                self.assertTrue(genres[0]["top_titles"][0]["href"].startswith("/title/"))
                actor = data["overview"]["actors"][0]
                self.assertEqual((actor["label"], actor["titles"], actor["mean_score"], actor["minutes"]), ("Fixture Actor", 1, 8, 100))
                self.assertEqual(actor["top_titles"][0]["character"], "Fixture Character")
                self.assertEqual(actor["top_titles"][0]["character_image"], "https://artworks.thetvdb.com/role.jpg")
            else:
                self.assertEqual(genres, [])
                self.assertEqual(data["overview"]["actors"], [])
        self.assertEqual(len(generations), 1)
        self.assertEqual((await self.client.get("/tracking/profile/statistics-fixture/stats/overview", params={"media_type": "game"})).status_code, 422)

    async def test_settled_statistics_reads_only_the_requested_scope_without_writes(self):
        await self.build()
        statements = []

        def record(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        event.listen(self.engine.sync_engine, 'before_cursor_execute', record)
        try:
            response = await self.client.get('/tracking/profile/statistics-fixture/stats/overview',
                                             params={'media_type': 'movie'})
        finally:
            event.remove(self.engine.sync_engine, 'before_cursor_execute', record)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['overview']['totals']['watched_titles'], 1)
        self.assertNotIn('overview', response.json()['profile'])
        self.assertEqual(len(statements), 1, statements)
        self.assertIn('user_stats_snapshots.payload[', statements[0])
        self.assertNotIn('user_settings', statements[0])

    async def test_named_genre_matches_string_and_object_metadata_without_broadening(self):
        from core.browse import local_query
        async with self.Session() as db:
            db.add_all([Media(title=title, media_type=MediaType.movie, tmdb_data={"genres": genres}) for title, genres in [
                ("String genre", ["Suspense"]), ("Object genre", [{"name": "Suspense"}]), ("Different genre", ["Drama"])]])
            await db.commit()
            query = local_query("movie", term="", genres=["name:Suspense"], start=None, end=None, status="", provider=None,
                                region="US", sort="title", show_anime=True)
            self.assertEqual({m.title for m in (await db.scalars(query)).all()}, {"String genre", "Object genre"})

    async def test_two_workers_cannot_claim_same_job(self):
        claims = await asyncio.gather(snapshots.claim_next(self.Session), snapshots.claim_next(self.Session))
        self.assertEqual(sum(c is not None for c in claims), 1)

    async def test_non_utc_database_timezone_does_not_delay_initial_or_purge_work(self):
        await self.build()
        async with self.Session() as db:
            await db.execute(text("SET LOCAL TIME ZONE 'Europe/Berlin'"))
            other = User(email="timezone@example.org", username="timezone", api_key="timezone-fixture")
            db.add(other)
            await db.flush()
            state = await db.get(UserStatsState, other.id)
            self.assertLess(abs((state.next_due_at - snapshots.utcnow()).total_seconds()), 5)
            await db.execute(delete(WatchEvent).where(WatchEvent.user_id == self.user_id))
            await db.commit()
        self.assertLess(abs(((await self.state()).next_due_at - snapshots.utcnow()).total_seconds()), 5)

    async def test_expired_worker_cannot_publish_after_lease_reassignment(self):
        first = await snapshots.claim_next(self.Session)
        result = await snapshots.compute(first, self.Session)
        async with self.Session() as db:
            await db.execute(update(UserStatsState).values(lease_until=snapshots.utcnow() - timedelta(seconds=1)))
            await db.commit()
        second = await snapshots.claim_next(self.Session)
        self.assertNotEqual(first["token"], second["token"])
        self.assertFalse(await snapshots.publish(first, result, self.Session))
        self.assertTrue(await snapshots.publish(second, await snapshots.compute(second, self.Session), self.Session))

    async def test_fact_revision_race_keeps_dirty_and_does_not_publish_stale_snapshot(self):
        claim = await snapshots.claim_next(self.Session)
        result = await snapshots.compute(claim, self.Session)
        async with self.Session() as db:
            await db.execute(update(TrackedEntry).values(manual_score=6))
            await db.commit()
        self.assertFalse(await snapshots.publish(claim, result, self.Session))
        state = await self.state()
        self.assertTrue(state.dirty)
        self.assertIsNone(state.active_snapshot_id)

    async def test_shared_metadata_revision_rejects_stale_computation(self):
        claim = await snapshots.claim_next(self.Session)
        result = await snapshots.compute(claim, self.Session)
        async with self.Session() as db:
            await db.execute(update(Media).where(Media.id == self.media_id).values(runtime=120))
            await db.commit()
        self.assertFalse(await snapshots.publish(claim, result, self.Session))
        self.assertTrue((await self.state()).dirty)

    async def test_completion_removal_invalidates_immediately(self):
        await self.build()
        async with self.Session() as db:
            await db.execute(update(WatchEvent).where(WatchEvent.user_id == self.user_id).values(completed=False))
            await db.commit()
        self.assertIsNone((await self.state()).active_snapshot_id)

    async def test_failed_build_retains_last_good_generation_and_retries(self):
        await self.build()
        previous = (await self.state()).active_snapshot_id
        async with self.Session() as db:
            await db.execute(update(TrackedEntry).values(manual_score=6))
            await db.commit()
        await self.force_due()
        claim = await snapshots.claim_next(self.Session)
        await snapshots.record_failure(claim, self.Session)
        state = await self.state()
        self.assertEqual(state.active_snapshot_id, previous)
        self.assertEqual(state.error_code, "calculation_failed")
        self.assertGreater(state.next_due_at, snapshots.utcnow())
        self.assertIsNone(state.lease_token)

    async def test_unchanged_due_check_skips_calculation_without_new_compute_time(self):
        await self.build()
        previous = (await self.state()).active_snapshot_id
        await self.force_due()
        self.assertEqual(await snapshots.claim_next(self.Session), {"skipped": True})
        self.assertEqual((await self.state()).active_snapshot_id, previous)

    async def test_startup_preserves_current_snapshot_and_daily_deadline(self):
        await self.build()
        before = await self.state()
        await snapshots.prepare_startup(self.Session)
        after = await self.state()
        self.assertEqual(after.active_snapshot_id, before.active_snapshot_id)
        self.assertEqual(after.next_due_at, before.next_due_at)
        self.assertIsNone(await snapshots.claim_next(self.Session))

    async def test_deployment_queues_upgrade_and_keeps_readable_statistics(self):
        await self.build()
        previous = (await self.state()).active_snapshot_id
        async with self.Session() as db:
            await db.execute(update(UserStatsSnapshot).values(contract_version=snapshots.CONTRACT_VERSION - 1))
            await db.commit()
        await snapshots.prepare_startup(self.Session)
        self.assertLessEqual((await self.state()).next_due_at, snapshots.utcnow())
        response = await self.client.get('/tracking/profile/statistics-fixture/stats/overview')
        self.assertEqual(response.json()['status'], 'ready')
        self.assertTrue(response.json()['refreshing'])
        self.assertEqual(response.json()['generation'], previous)
        self.assertEqual((await self.state()).active_snapshot_id, previous)
        self.assertEqual(await snapshots.run_due(self.Session), 1)
        state = await self.state()
        self.assertNotEqual(state.active_snapshot_id, previous)
        self.assertGreater(state.next_due_at, snapshots.utcnow() + timedelta(hours=23))

    async def test_incompatible_snapshot_retained_without_serving_invalid_shape(self):
        await self.build()
        previous = (await self.state()).active_snapshot_id
        async with self.Session() as db:
            await db.execute(update(UserStatsSnapshot).values(contract_version=0, payload={'all': {}}))
            await db.commit()
        response = await self.client.get('/tracking/profile/statistics-fixture/stats/overview')
        self.assertEqual(response.json()['status'], 'pending')
        self.assertIsNone(response.json()['overview'])
        self.assertEqual((await self.state()).active_snapshot_id, previous)
        claim = await snapshots.claim_next(self.Session)
        await snapshots.record_failure(claim, self.Session)
        retry_at = (await self.state()).next_due_at
        await self.client.get('/tracking/profile/statistics-fixture/stats/overview')
        self.assertEqual((await self.state()).next_due_at, retry_at)

    async def test_bulk_sensitive_removal_purges_snapshot_immediately(self):
        await self.build()
        async with self.Session() as db:
            await db.execute(delete(WatchEvent).where(WatchEvent.user_id == self.user_id))
            await db.commit()
        self.assertIsNone((await self.state()).active_snapshot_id)
        async with self.Session() as db:
            self.assertEqual(list(await db.scalars(select(UserStatsSnapshot))), [])
        response = await self.client.get("/tracking/profile/statistics-fixture/stats/overview")
        self.assertEqual(response.json()["status"], "pending")

    async def test_rolled_back_fact_change_does_not_invalidate_published_generation(self):
        await self.build()
        before = await self.state()
        async with self.Session() as db:
            await db.execute(delete(WatchEvent))
            await db.rollback()
        after = await self.state()
        self.assertEqual(after.source_revision, before.source_revision)
        self.assertEqual(after.active_snapshot_id, before.active_snapshot_id)

    async def test_private_profile_access_changes_immediately_for_cached_data(self):
        await self.build()
        async with self.Session() as db:
            await db.execute(update(UserProfileData).values(privacy_level=PrivacyLevel.private))
            await db.commit()
            self.viewer = await db.get(User, self.user_id)
        self.assertEqual((await self.client.get("/tracking/profile/statistics-fixture/stats/overview")).status_code, 200)
        self.viewer = None
        self.assertEqual((await self.client.get("/tracking/profile/statistics-fixture/stats/overview")).status_code, 403)
        async with self.Session() as db:
            other = User(email='private-reader@example.test', username='private-reader', api_key='private-reader')
            db.add(other)
            await db.commit()
            self.viewer = other
        self.assertEqual((await self.client.get("/tracking/profile/statistics-fixture/stats/overview")).status_code, 403)

    async def test_visibility_change_invalidates_existing_generation(self):
        await self.build()
        async with self.Session() as db:
            await db.execute(update(GlobalSettings).values(show_anime=False))
            await db.commit()
        self.assertIsNone((await self.state()).active_snapshot_id)

    async def test_snapshot_pointer_rejects_another_users_generation(self):
        await self.build()
        previous = (await self.state()).active_snapshot_id
        async with self.Session() as db:
            other = User(email="other@example.org", username="other", api_key="other-key")
            db.add(other)
            await db.flush()
            await db.execute(update(UserStatsState).where(UserStatsState.user_id == other.id).values(active_snapshot_id=previous))
            with self.assertRaises(IntegrityError):
                await db.commit()

    async def test_user_deletion_cleans_state_and_snapshots(self):
        await self.build()
        async with self.Session() as db:
            await db.execute(delete(User).where(User.id == self.user_id))
            await db.commit()
            self.assertIsNone(await db.get(UserStatsState, self.user_id))
            self.assertEqual(list(await db.scalars(select(UserStatsSnapshot))), [])

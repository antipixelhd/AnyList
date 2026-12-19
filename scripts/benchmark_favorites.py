"""Compare Favorites backend reads against the same disposable PostgreSQL fixtures."""

import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from uuid import uuid4

from sqlalchemy import delete, event, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

TABLES = {
    'users', 'user_profiles', 'tracking_preferences', 'global_settings', 'shows', 'media',
    'tracked_entries', 'media_favorites', 'follows', 'tracking_activity', 'catalogue_entities', 'catalogue_identities',
    'game_favorites', 'game_entries', 'game_child_states', 'game_achievements', 'game_achievement_unlocks',
    'watch_events', 'game_activity', 'user_settings', 'catalogue_legacy_links', 'ratings',
}


async def measure(url, tracked, screen, games, runs, compare, overview):
    from fastapi import BackgroundTasks, Response
    from fastapi.encoders import jsonable_encoder
    from models import Base, GlobalSettings, Media, Show, User, UserProfileData, WatchEvent
    from models.base import MediaType, PrivacyLevel
    from models.catalogue import CatalogueEntity
    from models.games import GameFavorite
    from models.tracking import MediaFavorite, TrackedEntry, TrackingPreferences
    from routers.games import favorites as game_favorites
    from routers.tracking import person, person_header

    schema = 'favorites_bench_' + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={'server_settings': {'search_path': schema}})
    session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(
                sync, tables=[table for table in Base.metadata.sorted_tables if table.name in TABLES],
            ))
            await conn.run_sync(install_favorite_capture)
        async with session.begin() as db:
            owner = User(id=1, username='favorites-benchmark', email='favorites@example.test', api_key='favorites-bench', games_access=True)
            db.add_all([owner, GlobalSettings(id=1, show_anime=False)])
            await db.flush()
            db.add_all([UserProfileData(user_id=1, privacy_level=PrivacyLevel.public),
                        TrackingPreferences(user_id=1, favorite_order=list(range(screen, 0, -1)))])
            metadata = {'genres': ['Drama'], 'production_companies': [{'name': 'Fixture Studio'}], 'padding': 'x' * 3072}
            await db.execute(insert(Media), [
                dict(id=i, title=f'Title {i}', media_type=MediaType.movie if i % 2 else MediaType.series,
                     poster_path=f'/fixture-{i}.jpg', overview='Synthetic synopsis ' * 15, tmdb_data=metadata)
                for i in range(1, tracked + 1)
            ])
            await db.execute(insert(TrackedEntry), [
                dict(user_id=1, media_id=i, favorite=i == 1, manual_score=8,
                     status='completed' if overview else 'planning') for i in range(1, tracked + 1)
            ])
            await db.execute(insert(MediaFavorite), [dict(user_id=1, media_id=i) for i in range(2, screen + 1)])
            await db.execute(insert(CatalogueEntity), [
                dict(id=i, kind='game', name=f'Game {i}', image_url=f'https://example.test/game-{i}.jpg', attributes={})
                for i in range(1, games + 1)
            ])
            await db.execute(insert(GameFavorite), [dict(user_id=1, work_id=i, position=i) for i in range(1, games + 1)])
            if overview:
                await seed_overview_history(db, tracked, Media, MediaType, Show, TrackedEntry, WatchEvent)

        statements = 0

        @event.listens_for(engine.sync_engine, 'before_cursor_execute')
        def count(*_args):
            nonlocal statements
            statements += 1

        async def call(read, **params):
            async with session() as db:
                return await read(username=owner.username, db=db, viewer=owner, **params)

        async def baseline():
            header = await call(person_header)
            profile, game_page = await asyncio.gather(call(person), call(game_favorites, offset=0, limit=50))
            return header, profile, game_page

        def fingerprint(header, screen_items, game_items, game_total):
            return header, [(item['id'], item['type'], item['title'], item['poster']) for item in screen_items], game_items, game_total

        async def samples(read, extract):
            timings, sizes, counts = [], [], []
            identity = None
            for _ in range(runs):
                start, sql_before = perf_counter(), statements
                response = jsonable_encoder(await read())
                sizes.append(len(json.dumps(response, separators=(',', ':'), ensure_ascii=False).encode()))
                timings.append((perf_counter() - start) * 1000)
                counts.append(statements - sql_before)
                observed = extract(response)
                assert identity is None or observed == identity
                identity = observed
            return {
                'first_ms': round(timings[0], 2), 'median_ms': round(median(timings[1:]), 2),
                'json_bytes': sizes[-1], 'sql_statements': counts[-1],
            }, identity

        old, expected = await samples(baseline, lambda payload: fingerprint(
            payload[0], payload[1]['favorites'],
            [(row['subject']['catalogue_id'], row['title'], row['image_url']) for row in payload[2]['results']],
            payload[2]['total'],
        ))
        report = {'tracked': tracked, 'screen_favorites': screen, 'game_favorites': games, 'baseline': old}
        if overview:
            from routers.games import profile_activity
            from routers.tracking import profile_stats

            async def overview_reads():
                profile = await call(person)
                sections = await asyncio.gather(
                    call(profile_stats, media_type='movie', year=None),
                    call(profile_stats, media_type='series', year=None),
                    call(game_favorites, offset=0, limit=8),
                    call(profile_activity, limit=12),
                )
                return [profile, *sections]

            report['historical_overview'], _ = await samples(overview_reads, lambda response: response)
        if compare:
            from routers.tracking import people_favorites
            new, actual = await samples(
                lambda: call(people_favorites, response=Response(), background=BackgroundTasks(),
                             show_screen=True, show_games=True, game_offset=0),
                lambda payload: fingerprint(
                    payload['profile'], payload['screen'],
                    [(item['id'], item['title'], item['poster']) for item in payload['games']['items']], payload['games']['total'],
                ),
            )
            assert actual == expected, 'Favorites membership, order, artwork or header changed'
            from dependencies import get_optional_user_or_api_key
            from core import profile_favorites
            from db import get_db
            from fastapi import FastAPI
            import httpx
            from routers.games import router as games_router
            from routers.tracking import router

            app = FastAPI()
            app.include_router(router, prefix='/tracking')
            app.include_router(games_router)

            async def api_session():
                async with session() as db:
                    yield db

            viewer = owner
            app.dependency_overrides[get_db] = api_session
            app.dependency_overrides[get_optional_user_or_api_key] = lambda: viewer
            path = f'/tracking/people/{owner.username}/favorites'
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
                from routers.tracking import FavoriteOrderBody

                assert FavoriteOrderBody(media_ids=list(range(screen))).media_ids == list(range(screen))
                response = await client.get(path)
                assert response.status_code == 200 and response.headers['cache-control'] == 'private, no-store'
                live = response.json()
                profile_favorites.settings.profile_favorites_read_model = True
                assert (await client.get(path)).json() == live

                async def prepared_read():
                    before = statements
                    result = await client.get(path)
                    assert result.status_code == 200 and statements - before == 1
                    return result.json()

                prepared, _ = await samples(prepared_read, lambda payload: payload)
                assert await prepared_read() == live
                if overview:
                    summary_path = f'/tracking/profile/{owner.username}/stats/overview-summary'
                    report['overview_summary'] = await verify_overview_summary(
                        client, summary_path, session, owner, samples, lambda: statements,
                    )
                    overview_path = f'/tracking/people/{owner.username}/overview'
                    report['overview_prepared'] = await verify_overview_page(
                        client, overview_path, session, owner, samples, lambda: statements,
                    )
                assert (await client.get(path, params={'show_screen': False, 'show_games': False})).json() == {
                    'profile': expected[0], 'screen': [], 'games': None,
                }
                page = (await client.get(path, params={'game_offset': 50})).json()['games']
                assert page['total'] == games
                assert [item['id'] for item in page['items']] == list(range(51, min(games, 100) + 1))
                past_end = (await client.get(path, params={'game_offset': games + 1})).json()['games']
                assert past_end == {'total': games, 'items': []}
                viewer = User(id=2, username='visitor', games_access=False)
                public = await client.get(path, params={'show_screen': False})
                assert public.status_code == 200 and len(public.json()['screen']) == screen
                assert public.json()['games'] is None
                if overview:
                    visitor_page = await client.get(overview_path, params={'show_screen': False})
                    assert visitor_page.status_code == 200
                    assert visitor_page.json()['summaries'] and not visitor_page.json()['game_activity']

                async def revisions():
                    async with session() as db:
                        return dict((await db.execute(text("""
                            SELECT variant, revision FROM read_model_documents
                            WHERE namespace = 'profile_favorites' AND identity = '1'
                        """))).all())

                before = await revisions()
                async with session.begin() as db:
                    prefs = await db.get(TrackingPreferences, owner.id)
                    prefs.favorite_order = list(reversed(prefs.favorite_order))
                reordered = await client.get(path)
                assert reordered.json()['screen'][0]['id'] == 1
                after = await revisions()
                assert after == {'screen': before['screen'] + 1, 'game': before['game']}
                async with session.begin() as db:
                    favorite = await db.get(GameFavorite, (owner.id, games))
                    favorite.position = 0
                viewer = owner
                assert (await client.get(path)).json()['games']['items'][0]['id'] == games
                assert await revisions() == {'screen': after['screen'], 'game': after['game'] + 1}
                viewer = User(id=2, username='visitor', games_access=False)
                async with session.begin() as db:
                    from core.media_images import IMAGE_POLICY_VERSION

                    hidden = await db.get(Media, 2)
                    hidden.tmdb_data = {'genres': [{'name': 'Animation'}], 'original_language': 'ja'}
                    independent = await db.get(Media, 3)
                    independent.tmdb_data = {'_anylist_images': {'version': IMAGE_POLICY_VERSION, 'primary_poster': '/selected.jpg'}}
                    await db.execute(delete(TrackedEntry).where(TrackedEntry.user_id == owner.id, TrackedEntry.media_id == 3))
                visible = {item['id']: item for item in (await client.get(path)).json()['screen']}
                assert 1 in visible and 2 not in visible and visible[3]['poster'] == '/selected.jpg'
                async with session.begin() as db:
                    settings = await db.get(GlobalSettings, 1)
                    settings.show_anime = True
                before = statements
                assert 2 in {item['id'] for item in (await client.get(path)).json()['screen']}
                assert statements - before == 1
                async with session.begin() as db:
                    profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == owner.id))
                    profile.privacy_level = PrivacyLevel.private
                assert (await client.get(path)).status_code == 403
                if overview:
                    assert (await client.get(summary_path)).status_code == 403
                    assert (await client.get(overview_path)).status_code == 403
                viewer = owner
                assert (await client.get(path)).status_code == 200
                profile_favorites.settings.profile_favorites_read_model = False
            report.update(focused=new, prepared=prepared, matching=True)
        print(json.dumps(report), flush=True)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def install_favorite_capture(connection):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from migrations.versions import (
        mt108_read_model_foundation, mt119_profile_favorite_sources, mt120_profile_summary_sources,
        mt121_profile_activity_sources, mt147_read_model_push_invalidation,
    )

    with Operations.context(MigrationContext.configure(connection)):
        mt108_read_model_foundation.upgrade()
        mt147_read_model_push_invalidation.upgrade()
        mt119_profile_favorite_sources.upgrade()
        mt120_profile_summary_sources.upgrade()
        mt121_profile_activity_sources.upgrade()


async def seed_overview_history(db, tracked, Media, MediaType, Show, TrackedEntry, WatchEvent):
    from models.games import GameActivity, GameEntry
    from models.tracking import TrackingActivity

    movie, series = await db.get(Media, 1), await db.get(Media, 2)
    movie.runtime, series.tmdb_id = 90, 200
    entries = (await db.scalars(select(TrackedEntry).where(TrackedEntry.user_id == 1,
        TrackedEntry.media_id.in_([1, 2])))).all()
    for entry in entries:
        entry.status = 'completed' if entry.media_id == 1 else 'planning'
    db.add(Show(id=1, title='Fixture show', tmdb_id=200))
    await db.flush()
    db.add(Media(id=tracked + 1, title='Fixture episode', media_type=MediaType.episode, show_id=1,
                 season_number=1, episode_number=1, runtime=42))
    await db.flush()
    db.add_all([
        WatchEvent(user_id=1, media_id=1, completed=True, watched_at=datetime(2026, 1, 1), play_count=2),
        WatchEvent(user_id=1, media_id=tracked + 1, completed=True, watched_at=datetime(2026, 1, 1), play_count=1),
    ])
    await db.execute(insert(WatchEvent).values(user_id=1, media_id=1, completed=True, play_count=1))
    db.add_all([
        TrackingActivity(user_id=1, media_id=1, status='completed',
                         payload={'status_changed': True}, created_at=datetime(2026, 3, 1)),
        GameEntry(user_id=1, work_id=1, status='completed', completion_seconds=1200),
        GameActivity(user_id=1, work_id=1, status='completed',
                     payload={'status_changed': True}, created_at=datetime(2026, 3, 2)),
    ])


async def verify_overview_page(client, path, session, owner, samples, statements):
    from unittest.mock import patch
    from core import game_activity
    from core.config import settings
    from models.games import GameEntry

    person = f'/tracking/people/{owner.username}'
    games = f'/tracking/games/users/{owner.username}'
    overview_summary = f'/tracking/profile/{owner.username}/stats/overview-summary'

    async def get(url):
        response = await client.get(url)
        assert response.status_code == 200, response.text
        return response.json()

    async def previous():
        profile = await get(person)
        other = await asyncio.gather(get(overview_summary), get(f'{games}/favorites?limit=8'),
                                     get(f'{games}/activity?limit=12'))
        return [profile, *other]

    settings.profile_overview_read_model = True
    try:
        baseline, (profile, old_summary, old_favorites, old_activity) = await samples(previous, lambda response: response)
        old_favorites, old_activity = old_favorites['results'], old_activity['results']
        assert profile['recent_activity'] and old_activity
        first = await client.get(path)
        assert first.status_code == 200, first.text
        data = first.json()
        assert data['summaries'] == old_summary
        assert data['screen_activity'] == [
            {**card, 'media': {key: card['media'][key] for key in ('id', 'type', 'title', 'poster')}}
            for card in profile['recent_activity']
        ]
        assert data['game_activity'] == old_activity
        assert [(card['id'], card['poster']) for card in data['game_favorites']] == [
            (card['subject']['catalogue_id'], card['image_url']) for card in old_favorites
        ]
        assert data['screen_favorites'] == [
            {key: card[key] for key in ('id', 'type', 'title', 'poster')} for card in profile['favorites']
        ]

        async def settled():
            before = statements()
            result = await client.get(path)
            assert result.status_code == 200 and statements() - before == 1
            return result.json()

        prepared, actual = await samples(settled, lambda response: response)
        assert actual == data
        hidden = (await client.get(path, params={'show_screen': False, 'show_games': False})).json()
        assert not hidden['summaries'] and not hidden['screen_activity'] and not hidden['game_activity']
        async with session.begin() as db:
            row = await db.scalar(select(GameEntry).where(GameEntry.user_id == owner.id, GameEntry.work_id == 1))
            row.completion_seconds = 1800
        corrected = (await client.get(path)).json()
        assert corrected['game_activity'][0]['payload']['completion_seconds'] == 1800
        assert await settled() == corrected
        settings.profile_overview_read_model = False
        settings.profile_favorites_read_model = False
        live, live_data = await samples(lambda: get(path), lambda response: response)
        assert live_data == corrected

        async def fail_activity(db, *_args, **_kwargs):
            await db.execute(text('SELECT 1 / 0'))

        with patch.object(game_activity, 'rows', fail_activity):
            partial = await get(path)
        assert partial == {**corrected, 'game_activity': None}
        return {'previous': baseline, 'live': live, 'settled': prepared}
    finally:
        settings.profile_overview_read_model = False
        settings.profile_favorites_read_model = True


async def verify_overview_summary(client, path, session, owner, samples, statements):
    from core.config import settings
    from models import Show, WatchEvent

    async def expected():
        metrics = {}
        for kind in ('movie', 'series'):
            response = await client.get(f'/tracking/profile/{owner.username}/stats/summary', params={'media_type': kind})
            assert response.status_code == 200
            data = response.json()
            metrics[kind] = {
                'current': {'total': data['current']['total']},
                'viewing': {'estimated_watch_minutes': data['viewing']['estimated_watch_minutes']},
                'scores': {'average': data['scores']['average']},
                'genres': data['genres'],
            }
        return metrics

    settings.profile_overview_read_model = True
    try:
        legacy = await expected()
        assert legacy['movie']['viewing']['estimated_watch_minutes'] == 180, legacy
        assert legacy['series']['viewing']['estimated_watch_minutes'] == 0
        first = await client.get(path)
        assert first.status_code == 200 and first.json() == legacy, (first.status_code, first.json(), legacy)

        async def settled():
            before = statements()
            result = await client.get(path)
            assert result.status_code == 200 and statements() - before == 1
            return result.json()

        prepared, actual = await samples(settled, lambda response: response)
        assert actual == legacy
        async with session.begin() as db:
            event = await db.scalar(select(WatchEvent).where(WatchEvent.play_count == 2))
            event.play_count = 3
        updated = await client.get(path)
        assert updated.json() == await expected()
        assert updated.json()['movie']['viewing']['estimated_watch_minutes'] == 270
        async with session.begin() as db:
            (await db.get(Show, 1)).tmdb_id = 201
        rebound = await client.get(path)
        assert rebound.json() == await expected()
        assert rebound.json()['series']['viewing']['estimated_watch_minutes'] == 42
        return prepared
    finally:
        settings.profile_overview_read_model = False


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-only', action='store_true')
    parser.add_argument('--overview', action='store_true', help='Also measure the five current Overview reads')
    parser.add_argument('--runs', type=int, default=11)
    options = parser.parse_args()
    url = os.environ.get('FAVORITES_TEST_DATABASE_URL')
    if not url or options.runs < 2:
        parser.error('Set FAVORITES_TEST_DATABASE_URL and use at least two runs.')
    target = make_url(url)
    if target.host not in {'localhost', '127.0.0.1', '::1'} or target.database != 'anylist_favorites_test':
        parser.error('Use a local disposable anylist_favorites_test database.')
    os.environ['DATABASE_URL'] = url
    os.environ.setdefault('SECRET_KEY', 'favorites-benchmark-only')
    for fixture in [(500, 10, 10), (10000, 600, 300)]:
        await measure(url, *fixture, options.runs, not options.baseline_only, options.overview)


if __name__ == '__main__':
    asyncio.run(main())

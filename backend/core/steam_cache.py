"""Public app evidence and viewer-scoped progress have separate durable stores."""
import asyncio
import hashlib
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import undefer

from core.steam import SteamError
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.games import GameAchievement, GameAchievementUnlock
from models.steam import SteamConnection, SteamPlayerGame

PUBLIC_KIND = 'steam_import_app'
ACHIEVEMENT_JOB_KINDS = ('game_achievement_job', 'game_achievement_globals',
                         'game_achievement_schema', 'game_achievement_groups')


def player_achievement_flags(user_id, app):
    """Only show observations from imported profiles still syncing this app."""
    cache = SteamPlayerGame
    connection = SteamConnection
    return select(func.jsonb_agg(cache.achievement_flags)).join(connection,
        (connection.user_id == cache.user_id) & (connection.steam_id == cache.steam_id)).where(
        cache.user_id == user_id, cache.app_id == app, cache.achievement_flags.is_not(None),
        connection.imported.is_(True), connection.sync_achievements.is_(True),
        connection.selection.contains([app])).scalar_subquery()


async def sync_cached_unlocks(db, user_id, steam_id, work_id, app):
    """Project the current private Steam flags into the editable unlock rows."""
    connection = await db.scalar(select(SteamConnection).where(
        SteamConnection.user_id == user_id, SteamConnection.steam_id == steam_id,
        SteamConnection.imported.is_(True), SteamConnection.sync_achievements.is_(True),
        SteamConnection.selection.contains([app])))
    if connection is None:
        return
    cache = await db.scalar(select(SteamPlayerGame).where(
        SteamPlayerGame.user_id == user_id, SteamPlayerGame.steam_id == steam_id,
        SteamPlayerGame.app_id == app).options(undefer(SteamPlayerGame.achievement_flags)).with_for_update())
    flags = getattr(cache, 'achievement_flags', None) if cache else None
    definitions = list(await db.scalars(select(GameAchievement).where(
        GameAchievement.work_id == work_id, GameAchievement.app_id == app,
        GameAchievement.active.is_(True))))
    if not definitions or not isinstance(flags, dict):
        return
    await db.execute(delete(GameAchievementUnlock).where(
        GameAchievementUnlock.user_id == user_id, GameAchievementUnlock.work_id == work_id,
        GameAchievementUnlock.source == 'steam',
        GameAchievementUnlock.achievement_id.in_([row.id for row in definitions])))
    unlocked = {row.api_name for row in definitions if flags.get(row.api_name) == 1}
    db.add_all([GameAchievementUnlock(user_id=user_id, work_id=work_id,
        achievement_id=row.id, source='steam') for row in definitions if row.api_name in unlocked])


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def progress_view(row, minutes, stamp):
    if row is None:
        return {'achievement_count': None, 'achievement_total': None, 'achievement_state': 'loading'}
    blocked = bool(row.retry_at and row.retry_at > stamp)
    return {'achievement_count': row.achievement_count, 'achievement_total': row.achievement_total,
        'achievement_refreshing': bool(row.lease_until and row.lease_until > stamp),
        'achievement_state': 'ready' if row.achievement_count is not None else 'unavailable' if blocked else 'loading',
        **({'achievement_checked_at': row.fetched_at.isoformat()} if row.fetched_at else {})}


STAGGER_WINDOW_SECONDS = 6 * 3600


def refresh_interval_for(user_id, app_id):
    """Spread passive 24h achievement sweeps deterministically across a 6h window."""
    if user_id is None or app_id is None:
        return timedelta(days=1)
    digest = hashlib.sha256(f'{user_id}:{app_id}'.encode('utf-8')).digest()
    offset_seconds = int.from_bytes(digest[:4], 'big') % STAGGER_WINDOW_SECONDS
    return timedelta(days=1, seconds=offset_seconds)


def progress_due(row, game, stamp, total=None):
    interval = refresh_interval_for(getattr(row, 'user_id', None), getattr(row, 'app_id', None))
    return not (row.retry_at and row.retry_at > stamp or row.lease_until and row.lease_until > stamp) and (
        not row.fetched_at or row.fetched_at <= stamp - interval or row.observed_playtime != game['playtime_minutes']
        or game.get('last_played') is not None and game['last_played'] != row.observed_last_played
        or total is not None and row.achievement_total != total)


async def read_progress(db, user_id, steam_id, games):
    if not games:
        return []
    rows = {row.app_id: row for row in await db.scalars(select(SteamPlayerGame).where(
        SteamPlayerGame.user_id == user_id, SteamPlayerGame.steam_id == steam_id,
        SteamPlayerGame.app_id.in_([game['app_id'] for game in games])))}
    stamp = now()
    totals = dict((await db.execute(select(MetadataSnapshot.external_id, MetadataSnapshot.payload['achievement_total'].as_integer()).where(
        MetadataSnapshot.provider == 'steam', MetadataSnapshot.kind == PUBLIC_KIND,
        MetadataSnapshot.external_id.in_([game['app_id'] for game in games])))).all())
    result = []
    for game in games:
        row = rows.get(game['app_id'])
        value = {**game, **progress_view(row, game['playtime_minutes'], stamp)}
        if totals.get(game['app_id']) is not None:
            value['achievement_total'] = totals[game['app_id']]
        value['achievement_refresh_due'] = row is None or progress_due(row, game, stamp, totals.get(game['app_id']))
        result.append(value)
    return result


async def load_progress(factory, user_id, steam_id, games, source, *, read_back=True,
                        include_change_markers=False):
    """Claim bounded missing reads; provider failures never invalidate the library."""
    if not games:
        return [], 0
    stamp, token = now(), uuid.uuid4().hex
    by_app = {game['app_id']: game for game in games}
    async with factory() as db:
        # Inserts are only needed for new games.  The old bulk INSERT ... ON
        # CONFLICT path still made PostgreSQL inspect every imported app on
        # every passive poll.  Existing rows are read without locks first and
        # only candidates that may need a provider refresh are locked below.
        existing = set(await db.scalars(select(SteamPlayerGame.app_id).where(
            SteamPlayerGame.user_id == user_id, SteamPlayerGame.steam_id == steam_id,
            SteamPlayerGame.app_id.in_(by_app))))
        missing = [app for app in by_app if app not in existing]
        if missing:
            await db.execute(insert(SteamPlayerGame).values([
                {'user_id': user_id, 'steam_id': steam_id, 'app_id': app} for app in missing]).on_conflict_do_nothing())
        rows = list(await db.scalars(select(SteamPlayerGame).where(SteamPlayerGame.user_id == user_id,
            SteamPlayerGame.steam_id == steam_id, SteamPlayerGame.app_id.in_(by_app))))
        totals = dict((await db.execute(select(MetadataSnapshot.external_id, MetadataSnapshot.payload['achievement_total'].as_integer()).where(
            MetadataSnapshot.provider == 'steam', MetadataSnapshot.kind == PUBLIC_KIND, MetadataSnapshot.external_id.in_(by_app)))).all())
        candidates = [row.app_id for row in rows if progress_due(row, by_app[row.app_id], stamp, totals.get(row.app_id))]
        if not candidates:
            await db.commit()
            if read_back:
                return await read_progress(db, user_id, steam_id, games), 0
            return [], 0
        # A concurrent poll can have claimed a candidate after the first read.
        # SKIP LOCKED keeps the passive scheduler from queueing behind it.
        rows = list(await db.scalars(select(SteamPlayerGame).where(
            SteamPlayerGame.user_id == user_id, SteamPlayerGame.steam_id == steam_id,
            SteamPlayerGame.app_id.in_(candidates)).with_for_update(skip_locked=True)))
        due = [row.app_id for row in rows if progress_due(row, by_app[row.app_id], stamp, totals.get(row.app_id))]
        for row in rows:
            if row.app_id in due:
                row.lease_token, row.lease_until = token, stamp + timedelta(minutes=2)
        await db.commit()
    results = {}
    flags_changed = {}
    refreshed = set()
    async def one(app):
        try:
            return app, await source.achievements(steam_id, app)
        except SteamError:
            return app, None
    for offset in range(0, len(due), 4):
        # The transport still enforces the shared cross-process provider budget.
        results.update(await asyncio.gather(*(one(app) for app in due[offset:offset+4])))
    if results:
        async with factory() as db:
            rows = await db.scalars(select(SteamPlayerGame).where(SteamPlayerGame.user_id == user_id,
                SteamPlayerGame.steam_id == steam_id, SteamPlayerGame.app_id.in_(results),
                SteamPlayerGame.lease_token == token).options(undefer(SteamPlayerGame.achievement_flags)).with_for_update())
            for row in rows:
                value = results[row.app_id]
                refreshed.add(row.app_id)
                row.lease_token = row.lease_until = None
                if value is not None and value.get('achievement_count') is not None:
                    flags_changed[row.app_id] = row.achievement_flags != value.get('achievement_flags')
                    row.achievement_count, row.achievement_total = value['achievement_count'], value.get('achievement_total')
                    row.achievement_flags = value.get('achievement_flags')
                    row.fetched_at, row.observed_playtime, row.retry_at = now(), by_app[row.app_id]['playtime_minutes'], None
                    if by_app[row.app_id].get('last_played') is not None:
                        row.observed_last_played = by_app[row.app_id]['last_played']
                else:
                    row.retry_at = now() + timedelta(minutes=15)
            await db.commit()
        await publish_totals(factory, {app: value['achievement_total'] for app, value in results.items()
            if value is not None and value.get('achievement_total') is not None})
    if read_back:
        async with factory() as db:
            values = await read_progress(db, user_id, steam_id, games)
            if include_change_markers:
                for value in values:
                    value['_achievement_flags_changed'] = flags_changed.get(value['app_id'], False)
                    value['_progress_refreshed'] = value['app_id'] in refreshed
            return values, len(due)
    return [], len(due)


async def save_public(factory, games, *, release_checked=False):
    """Save names/artwork for every game, regardless of personal import selection."""
    stamp = now()
    for offset in range(0, len(games), 200):
        values = []
        batch_games = games[offset:offset+200]
        async with factory() as db:
            existing = {row.external_id: row for row in await db.scalars(select(MetadataSnapshot).where(
                MetadataSnapshot.provider == 'steam', MetadataSnapshot.kind == PUBLIC_KIND,
                MetadataSnapshot.external_id.in_([game['app_id'] for game in batch_games])))}
            for game in batch_games:
                app = game['app_id']
                payload = {key: game[key] for key in ('name', 'poster', 'release_date', 'artwork_checked_at', 'poster_verified',
                    'game_class', 'igdb_id', 'classification_checked_at', 'igdb_classification', 'steam_app_type') if game.get(key) is not None}
                if release_checked:
                    payload.update(release_date=game.get('release_date'), release_checked_at=stamp.isoformat())
                previous = existing.get(app)
                prior = dict(previous.payload or {}) if previous else {}
                candidate = {**prior, **payload}
                # OwnedGames supplies a guessed Steam URL on every refresh.
                # Keep the same protection used by the SQL merge below when
                # deciding whether this poll actually needs a write.
                old_poster = prior.get('poster')
                if (old_poster and (prior.get('poster_verified') or str(old_poster).startswith('https://images.igdb.com/'))
                        and not payload.get('poster_verified')
                        and not str(payload.get('poster') or '').startswith('https://images.igdb.com/')):
                    candidate['poster'] = old_poster
                # A normal Steam poll that observes identical public evidence
                # must not rewrite 150 rows and advance their timestamps.
                if previous is None or release_checked or candidate != prior:
                    values.append({'provider': 'steam', 'kind': PUBLIC_KIND, 'external_id': app,
                                   'payload': payload, 'fetched_at': stamp})
            if release_checked:
                from core import catalogue
                await catalogue.write_lock(db)
                dates = {game['app_id']: game.get('release_date') for game in batch_games}
                rows = await db.execute(select(CatalogueIdentity.external_id, CatalogueEntity).join(
                    CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id).where(
                    CatalogueIdentity.namespace == 'steam.app', CatalogueIdentity.external_id.in_(dates))
                    .order_by(CatalogueEntity.id).with_for_update(of=CatalogueEntity))
                for app, work in rows:
                    release = dates.get(app)
                    if release and not (work.attributes or {}).get('release_date'):
                        catalogue.merge_fields(work, {'attributes': {'release_date': release,
                            'release_date_precision': 'day' if len(release) == 10 else 'month' if len(release) == 7 else 'year'}}, 'steam')
            if values:
                statement = insert(MetadataSnapshot).values(values)
                merged = func.coalesce(MetadataSnapshot.payload, cast('{}', JSONB)).op('||')(statement.excluded.payload)
                # OwnedGames supplies a guessed Steam URL on every refresh. Never
                # replace a verified cross-reference cover with that guess.
                merged = case(((func.coalesce(MetadataSnapshot.payload['poster_verified'].as_boolean(), False)
                    | MetadataSnapshot.payload['poster'].astext.startswith('https://images.igdb.com/'))
                    & ~func.coalesce(statement.excluded.payload['poster_verified'].as_boolean(), False)
                    & ~func.coalesce(statement.excluded.payload['poster'].astext, '').startswith('https://images.igdb.com/'),
                    merged.op('||')(func.jsonb_build_object('poster', MetadataSnapshot.payload['poster']))), else_=merged)
                await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot', set_={
                    'payload': merged,
                    'fetched_at': stamp}))
            await db.commit()


async def public_metadata(db, apps, *, artwork_context=False):
    """Two compact batch reads replace per-card provider lookups for known data."""
    cached = {row.external_id: dict(row.payload or {}) for row in await db.scalars(select(MetadataSnapshot).where(
        MetadataSnapshot.provider == 'steam', MetadataSnapshot.kind == PUBLIC_KIND, MetadataSnapshot.external_id.in_(apps)))}
    rows = await db.execute(select(CatalogueIdentity.external_id, CatalogueEntity.attributes['release_date'].astext,
        CatalogueEntity.name, CatalogueEntity.image_url, CatalogueEntity.attributes['game_class'].astext,
        CatalogueEntity.field_sources['attributes.game_class'].astext).join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
        .where(CatalogueIdentity.namespace == 'steam.app', CatalogueIdentity.external_id.in_(apps)))
    for app, release, name, image, game_class, category_source in rows:
        item = cached.setdefault(app, {})
        if release:
            item['release_date'] = release
        if name:
            item['name'] = name
        if image:
            item['poster'] = image
            if artwork_context and image.startswith('https://images.igdb.com/'):
                item['canonical_cover'] = True
        if category_source=='igdb' and game_class:
            item.update(game_class=game_class,classification_known=True)
    return cached


def merge_total(work, app, total, stamp):
    """The denominator is public catalogue data, never a frozen user percentage."""
    from core import catalogue
    if app in ((work.attributes or {}).get('steam_progress_apps') or []):
        totals=dict((work.attributes or {}).get('steam_progress_totals') or {})
        totals[app]=total
        catalogue.merge_fields(work,{'attributes':{'steam_progress_totals':totals}},'steam')
        if app!=(work.attributes or {}).get('steam_primary_app_id'):
            return
    if 'attributes.achievement_catalogue' in (work.protected_fields or []):
        return
    prior = dict((work.attributes or {}).get('achievement_catalogue') or {})
    if prior.get('total') == total and prior.get('steam_app_id') == app:
        return
    definitions = bool(prior.get('definitions_complete') and prior.get('total') == total)
    prior.update(total=total, steam_app_id=app, fetched_at=stamp.isoformat(),
        status='none' if total == 0 else 'complete' if definitions else 'partial', definitions_complete=definitions,
        definitions_stale=bool(prior.get('definitions_stale') or prior.get('total') != total), total_source='player_progress')
    catalogue.merge_fields(work, {'attributes': {'achievement_catalogue': prior}}, 'steam')


async def publish_totals(factory, totals):
    if not totals:
        return
    stamp = now()
    async with factory() as db:
        from core import catalogue
        await catalogue.write_lock(db)
        changed_catalogues = set()
        rows = await db.execute(select(CatalogueIdentity.external_id, CatalogueEntity).join(
            CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id).where(
            CatalogueIdentity.namespace == 'steam.app', CatalogueIdentity.external_id.in_(totals))
            .order_by(CatalogueEntity.id).with_for_update(of=CatalogueEntity))
        for app, work in rows:
            previous = (work.attributes or {}).get('achievement_catalogue') or {}
            # A secondary Steam app contributes to a combined work's totals,
            # but its schema is not the work's primary achievement catalogue.
            # Only invalidate the catalogue when the tracked primary total is
            # known to have changed.
            progress_apps = (work.attributes or {}).get('steam_progress_apps') or []
            if (type(previous.get('total')) is int and previous.get('total') != totals[app]
                    and (not progress_apps or previous.get('steam_app_id') == app)):
                changed_catalogues.add((work.id, app))
            merge_total(work, app, totals[app], stamp)
        from core.steam_targets import KIND
        mapped=await db.execute(select(MetadataSnapshot.external_id,CatalogueEntity).join(
            CatalogueEntity,CatalogueEntity.id==MetadataSnapshot.entity_id).where(
            MetadataSnapshot.provider=='steam',MetadataSnapshot.kind==KIND,MetadataSnapshot.external_id.in_(totals))
            .order_by(CatalogueEntity.id).with_for_update(of=CatalogueEntity))
        for app, work in mapped:
            merge_total(work,app,totals[app],stamp)
        # A player response is the first reliable signal that a game's public
        # achievement denominator changed. Keep the 7-day schema cache for
        # ordinary games, but push-invalidate only the affected app here. The
        # next catalogue request will enqueue the refresh without waking every
        # game's worker or fanning out to every user immediately.
        for work_id, app in changed_catalogues:
            await db.execute(update(MetadataSnapshot).where(
                MetadataSnapshot.provider == 'steam',
                MetadataSnapshot.entity_id == work_id,
                MetadataSnapshot.kind.in_(ACHIEVEMENT_JOB_KINDS),
                MetadataSnapshot.lease_until.is_(None),
                MetadataSnapshot.next_attempt_at.is_(None),
                MetadataSnapshot.error_code.is_(None),
                or_(MetadataSnapshot.kind == 'game_achievement_job',
                    MetadataSnapshot.coverage['steam_app_id'].astext == app),
            ).values(expires_at=None).execution_options(synchronize_session=False))
        statement = insert(MetadataSnapshot).values([{'provider': 'steam', 'kind': PUBLIC_KIND, 'external_id': app,
            'payload': {'achievement_total': total, 'achievement_total_checked_at': stamp.isoformat()}, 'fetched_at': stamp} for app, total in totals.items()])
        await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot', set_={
            'payload': func.coalesce(MetadataSnapshot.payload, cast('{}', JSONB)).op('||')(statement.excluded.payload), 'fetched_at': stamp}))
        await db.commit()

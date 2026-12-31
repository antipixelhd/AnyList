"""On-demand series enrichment shared by detail views and bounded maintenance."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, select, update

from core import catalogue, tmdb, tvdb
from core.catalogue_additive import fill_document
from core.catalogue_normalize import normalize_tmdb
from core.catalogue_providers import retry_after_seconds
from core.media_details import screen_work
from core.screen_metadata_policy import screen_sources
from models.base import MediaType
from models.catalogue import CatalogueCredit, CatalogueIdentity, MetadataSnapshot
from models.media import Media
from models.show import Show

log = logging.getLogger(__name__)
CHECKS = 'series_gap_checks'
NEGATIVE_TTL = timedelta(days=30)
LEASE = timedelta(minutes=3)
_running = set()


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class GapRetry(Exception):
    """Retry a transient or in-flight check independently of the weekly sweep."""

    def __init__(self, until, *, failed=False):
        self.until = until
        self.failed = failed
        super().__init__('Series enrichment pending')


def schedule(tasks, engine, media, details):
    """Use already rendered evidence. Do no SQL or provider work on the read path."""
    if (tasks is None or media.media_type != MediaType.series or not media.tmdb_id
            or not details.get('catalogue_id')):
        return
    if (media.poster_path or media.tvdb_id or details.get('poster')) and any(
            'actor' in person.get('role_codes', ()) for person in details.get('people', ())):
        return
    tasks.add_task(_on_view, engine, media.id)


async def _on_view(engine, media_id):
    from core.game_source_cache import session_factory
    from core.game_work import Priority, work_context
    from core.media_credits import _screen_providers

    key = (engine, media_id)
    if key in _running or len(_running) >= 8:
        return
    _running.add(key)
    try:
        async with session_factory(engine)() as db:
            media = await db.get(Media, media_id)
            if media:
                with work_context(Priority.RETRY):
                    await complete_series_gaps(db, media, await _screen_providers(db, None))
    except GapRetry:
        pass  # The snapshot carries the retry deadline for the next demand.
    except Exception as error:
        log.warning('Series enrichment %s failed (%s)', media_id, type(error).__name__)
    finally:
        _running.discard(key)


async def verified_poster(providers, name, premiere, native):
    # Search discovers candidates. A localized title or year cannot prove identity.
    async with providers.http.lane('tvdb'):
        hits = await tvdb.search_series(name, providers.tvdb_key, strict=True)
    incomplete = None
    for hit in [h for h in hits if h.get('image_url') and str(h.get('year')) == premiere[:4]][:3]:
        try:
            async with providers.http.lane('tvdb'):
                series = await tvdb.get_series_airtime(hit['tvdb_id'], providers.tvdb_key)
            if series.get('id') != hit['tvdb_id']:
                raise ValueError('Invalid TVDB series response')
            ids = {str(r.get('id')) for r in series.get('remoteIds') or []
                   if r.get('sourceName') == 'TheMovieDB.com'}
            image = series.get('image') or ''
            if (ids == {str(native)} and series.get('firstAired') == premiere
                    and image.startswith('https://artworks.thetvdb.com/banners/')):
                return image
        except Exception as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if status in (401, 403, 429):
                raise
            if status != 404:
                incomplete = error
    if incomplete:
        raise incomplete
    return None


async def _has_cast(db, work_id):
    return await db.scalar(select(CatalogueCredit.id).where(
        CatalogueCredit.work_id == work_id, CatalogueCredit.role == 'actor').limit(1))


async def _publish(db, media_id, native, work_id, premiere, cast, poster):
    media = await db.get(Media, media_id, populate_existing=True, with_for_update=True)
    if not media or media.media_type != MediaType.series or media.tmdb_id != native:
        return False
    work = await screen_work(db, media)
    linked = await db.scalar(select(CatalogueIdentity.entity_id).where(
        CatalogueIdentity.namespace == 'tmdb.series', CatalogueIdentity.external_id == str(native)))
    if not work or work.id != work_id or linked != work_id:
        return False
    await db.refresh(work, with_for_update=True)
    changed = False
    if cast and not await _has_cast(db, work_id):
        doc = normalize_tmdb({'id': native, 'name': work.name,
                              'aggregate_credits': {'cast': cast}}, 'series')
        repaired = await fill_document(db, doc, 'tmdb', credit_groups={'cast'})
        if repaired.id != work_id:
            raise catalogue.IdentityConflict('Series identity changed during cast repair')
        changed = True
    if (poster and not media.poster_path and not work.image_url
            and (work.attributes or {}).get('release_date') == premiere
            and not dict(await screen_sources(db, media)).get('tvdb')):
        catalogue.merge_fields(work, {'image_url': poster, 'attributes': {}}, 'tvdb')
        if work.image_url == poster:
            media.poster_path = poster
            await db.execute(update(Show).where(
                Show.tmdb_id == native, func.nullif(Show.poster_path, '').is_(None)
            ).values(poster_path=poster))
            changed = True
    return changed


async def complete_series_gaps(db, media, providers):
    """Claim missing sections on the exact primary snapshot, releasing locks before HTTP."""
    if not media or media.media_type != MediaType.series or not media.tmdb_id:
        return False
    native, media_id = media.tmdb_id, media.id
    work = await screen_work(db, media)
    if not work or work.kind != 'series':
        return False
    work_id, name = work.id, work.name
    premiere = (work.attributes or {}).get('release_date')
    poster = (providers.tvdb_key and not media.poster_path and not work.image_url
              and 'image_url' not in (work.protected_fields or [])
              and isinstance(premiere, str) and len(premiere) == 10
              and not dict(await screen_sources(db, media)).get('tvdb'))
    cast = providers.tmdb_key and not await _has_cast(db, work_id)
    if not cast and not poster:
        return False
    mapping = await catalogue.resolve_identity(db, 'tmdb.series', str(native))
    if not mapping or mapping.entity_id != work_id:
        return False
    query = select(MetadataSnapshot.id, MetadataSnapshot.coverage, MetadataSnapshot.lease_until,
                   MetadataSnapshot.next_attempt_at, MetadataSnapshot.fetched_at).where(
        MetadataSnapshot.provider == 'tmdb', MetadataSnapshot.kind == 'series',
        MetadataSnapshot.external_id == str(native), MetadataSnapshot.entity_id == work_id,
        MetadataSnapshot.payload.is_not(None)).with_for_update()
    snapshot = (await db.execute(query.add_columns(
        func.jsonb_typeof(MetadataSnapshot.payload['aggregate_credits']['cast']).label('aggregate')
    ))).one_or_none()
    stamp = now()
    if not snapshot or any(t and t > stamp for t in (snapshot.lease_until, snapshot.next_attempt_at)):
        await db.commit()
        return False
    coverage = snapshot.coverage or {}
    checks = dict(coverage.get(CHECKS) or {})
    due, pending = [], []
    for section, needed in [('cast', cast and snapshot.aggregate != 'array' and not coverage.get('credits_complete')),
                            ('poster', poster)]:
        if not needed:
            continue
        evidence = checks.get(section, {})
        if evidence.get('until', '') <= stamp.isoformat():
            due.append(section)
        elif evidence.get('state') != 'empty':
            pending.append(datetime.fromisoformat(evidence['until']))
    if not due:
        await db.commit()
        if pending:
            raise GapRetry(min(pending))
        return False

    token = uuid4().hex
    for section in due:
        checks[section] = {'token': token, 'until': (stamp + LEASE).isoformat(),
                           'attempts': checks.get(section, {}).get('attempts', 0)}
    await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.id == snapshot.id)
                     .values(coverage={**coverage, CHECKS: checks}))
    await db.commit()

    results, failures = {}, {}
    for section in due:
        try:
            async with asyncio.timeout(60):
                if section == 'cast':
                    async with providers.http.lane('tmdb'):
                        data = await tmdb.get_show_aggregate_credits(native, providers.tmdb_key)
                    if data.get('id') != native or not isinstance(data.get('cast'), list):
                        raise ValueError('Invalid TMDB aggregate response')
                    results[section] = data['cast']
                else:
                    results[section] = await verified_poster(providers, name, premiere, native)
        except Exception as error:
            failures[section] = error

    if any(results.values()):
        await catalogue.write_lock(db)
    current = (await db.execute(query)).one_or_none()
    if (not current or current.id != snapshot.id or current.fetched_at != snapshot.fetched_at
            or any(t and t > now() for t in (current.lease_until, current.next_attempt_at))):
        await db.commit()
        raise GapRetry(now() + LEASE)
    checks = dict(current.coverage.get(CHECKS) or {})
    if any(checks.get(section, {}).get('token') != token for section in due):
        await db.commit()
        raise GapRetry(now() + LEASE)
    changed = False
    if any(results.values()):
        changed = await _publish(db, media_id, native, work_id, premiere,
                                 results.get('cast'), results.get('poster'))
    for section in due:
        claim = checks.pop(section)
        if section in failures:
            error = failures[section]
            headers = getattr(getattr(error, 'response', None), 'headers', {})
            delay = max(retry_after_seconds(headers.get('Retry-After', ''), 0),
                        getattr(error, 'retry_after', None) or 0, 60 * 2 ** min(6, claim['attempts']))
            until = now() + timedelta(seconds=delay)
            checks[section] = {'state': 'retry', 'until': until.isoformat(), 'attempts': claim['attempts'] + 1}
            pending.append(until)
            log.warning('Series %s %s lookup failed (%s)', native, section, type(error).__name__)
        elif not results[section]:
            checks[section] = {'state': 'empty', 'until': (now() + NEGATIVE_TTL).isoformat()}
    await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.id == snapshot.id)
                     .values(coverage={**current.coverage, CHECKS: checks}))
    await db.commit()
    if pending:
        raise GapRetry(min(pending), failed=bool(failures))
    return changed

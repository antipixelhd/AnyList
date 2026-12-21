"""Resumable, quota-aware TVDB role artwork, matched only by verified identities."""
import uuid
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect, select, or_, String, update
from sqlalchemy.orm.attributes import set_committed_value

from core import catalogue, settings_store, tvdb, tmdb
from core.catalogue_providers import CatalogueProviders, ProviderHTTP, ProviderError, retry_after_seconds
from core.catalogue_normalize import normalize_tvdb
from core.principal_credits import principal_clause
from core.enrichment_retry import schedule_failure
from core.person_identities import canonical_people
from core.media_details import screen_work
from core.screen_characters import project_characters
from db import AsyncSessionLocal
from models import Media
from models.base import MediaType
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, CatalogueLegacyLink, MetadataSnapshot

KIND = 'character_art'
VERSION = 3


def result(row, status, now=None):
    return catalogue.background_status(row, status, now)


def media_binding(media):
    return [media.tmdb_id, media.tvdb_id, media.imdb_id]


def character_readiness(media, work_id):
    observation = inspect(media).dict.get('screen_character_observation')
    if observation and observation['work'] == work_id and observation['media'] == media_binding(media):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if datetime.fromisoformat(observation['until']) > now:
            return {'state': 'ready', 'pending': False, 'error': None, 'retry_after': 0,
                    'images': observation['images']}
    return {'state': 'pending', 'pending': True, 'error': None, 'retry_after': 0}


async def verified_binding(db, media, work):
    native_namespace = 'tvdb.' + work.kind
    values = (await db.execute(select(CatalogueIdentity.namespace, CatalogueIdentity.external_id).where(
        CatalogueIdentity.entity_id == work.id,
        CatalogueIdentity.namespace.in_((native_namespace, 'imdb.title')),
    ).order_by(CatalogueIdentity.external_id))).all()
    native = [value for namespace, value in values if namespace == native_namespace]
    imdb = [value for namespace, value in values if namespace == 'imdb.title']
    direct = str(media.tvdb_id) if media.tvdb_id else None
    conflict = bool(direct and native and direct not in native)
    return {'native': direct or (native[0] if len(native) == 1 else None), 'conflict': conflict,
            'imdb': media.imdb_id or (imdb[0] if len(imdb) == 1 else None),
            'native_ids': native, 'imdb_ids': imdb, 'media': media_binding(media)}


def matches_binding(row, work, binding):
    if row.entity_id != work.id:
        return False
    if 'binding' in (row.coverage or {}):
        return row.coverage['binding'] == binding
    if binding['conflict']:
        return False
    # Older snapshots can resume only if their verified native title is still
    # current. They did not record the input behind a negative remote search.
    payload = row.payload or {}
    title = payload.get('title') or {}
    native = payload.get('native')
    if not native or str(title.get('id')) != str(native):
        return False
    if binding['native'] and binding['native'] != str(native):
        return False
    imdb = [str(remote.get('id')) for remote in title.get('remoteIds') or []
            if remote.get('sourceName') == 'IMDB']
    if not binding['native'] and (binding['native_ids'] or not binding['imdb'] or binding['imdb'] not in imdb):
        return False
    return not imdb or all(value in imdb for value in [binding['imdb'], *binding['imdb_ids']] if value)


async def publish_observation(db, media, work, row):
    if await db.scalar(select(CatalogueLegacyLink.entity_id).where(CatalogueLegacyLink.media_id == media.id)) != work.id:
        return
    observation = {'work': work.id, 'media': media_binding(media),
        'until': row.expires_at.isoformat(), 'images': row.coverage.get('images', 0)}
    await db.execute(update(Media.__table__).where(Media.id == media.id).values(
        screen_character_observation=observation, updated_at=Media.updated_at))
    set_committed_value(media, 'screen_character_observation', observation)


async def request_tvdb(providers, path):
    # All optional calls use the shared rate lane and bounded Retry-After policy.
    try:
        token = await tvdb._get_token(providers.tvdb_key)
    except Exception as error:
        import httpx
        if isinstance(error, httpx.HTTPStatusError):
            raise ProviderError('rate_limited' if error.response.status_code == 429 else 'unauthorized',
                                retry_after_seconds(error.response.headers.get('Retry-After', ''), 60)) from None
        raise ProviderError('unavailable', 60) from None
    raw = await providers.http.request('tvdb', 'GET', tvdb.TVDB_BASE + path,
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'})
    return raw.get('data') if isinstance(raw, dict) else None


async def resolve_imdb_person(providers, imdb_id):
    raw = await providers.http.request('tmdb','GET','https://api.themoviedb.org/3/find/'+imdb_id,
        headers=tmdb.get_headers(providers.tmdb_key),params={'external_source':'imdb_id'})
    candidates = {r['id'] for r in (raw or {}).get('person_results') or []
                  if isinstance(r,dict) and type(r.get('id')) is int and r['id']>0}
    return next(iter(candidates)) if len(candidates)==1 else None


async def fill_character_art(db, media, user_id=None, *, providers=None, person_limit=8):
    await catalogue.write_lock(db)
    await db.refresh(media, attribute_names=['tmdb_id', 'tvdb_id', 'imdb_id', 'media_type', 'screen_character_observation'])
    work = await screen_work(db, media)
    if work is None:
        await db.commit()
        return {'state': 'unavailable', 'pending': False, 'retry_after': 0, 'error': None}
    display = character_readiness(media, work.id)
    if display['state'] == 'ready':
        await db.commit()
        return display
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    binding = await verified_binding(db, media, work)
    row = await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider == 'tvdb',
        MetadataSnapshot.kind == KIND, MetadataSnapshot.external_id == str(media.id)).with_for_update())
    same = row is not None and matches_binding(row, work, binding)
    state = catalogue.cached_refresh_status(row, now) if row is not None else None
    # Legacy failures before title verification have no binding or usable
    # payload. Keep their provider cooldown through the rollout anyway.
    legacy_backoff = row is not None and row.entity_id == work.id and 'binding' not in row.coverage
    if state == 'refreshing' or (same or legacy_backoff) and state in ('last_good', 'retry_pending'):
        await db.commit()
        return {**result(row, 'deferred', now), 'pending': True}
    if same and state == 'cached' and row.coverage.get('version') == VERSION:
        if row.error_code is None and not row.coverage.get('pending'):
            await publish_observation(db, media, work, row)
            await db.commit()
            return result(row, 'ready', now)
        await db.commit()
        return result(row, 'unavailable', now)
    if not binding['conflict']:
        if providers is None:
            providers = CatalogueProviders(ProviderHTTP(session_factory=AsyncSessionLocal),
                tvdb_key=await settings_store.get_user_tvdb_key(db, user_id))
            if providers.tvdb_key:
                providers.tmdb_key = await settings_store.get_user_tmdb_key(db, user_id)
        if not providers.tvdb_key:
            await db.commit()
            return {'state': 'unavailable', 'pending': False, 'retry_after': 0, 'error': 'missing_key'}
    if row is None:
        row = MetadataSnapshot(provider='tvdb', kind=KIND, external_id=str(media.id), entity_id=work.id)
        db.add(row)
    if not same:
        row.entity_id = work.id
        row.fetched_at = row.expires_at = row.next_attempt_at = row.error_code = None
        row.payload, row.coverage, row.attempts = {}, {'binding': binding}, 0
    token = uuid.uuid4().hex
    row.lease_token = token
    row.lease_until = now + timedelta(minutes=10)
    await db.commit()
    # Provider responses remain in the snapshot, not in canonical attributes.
    expired=row.expires_at and row.expires_at<=now
    payload = {} if expired or row.error_code=='identity_conflict' else dict(row.payload or {})
    try:
        if binding['conflict']:
            raise ProviderError('identity_conflict')
        native = payload.get('native') or binding['native']
        if not native and binding['imdb']:
            matches = await request_tvdb(providers, '/search/remoteid/' + binding['imdb'])
            candidates = {r[work.kind]['id'] for r in matches or [] if isinstance(r, dict)
                          and isinstance(r.get(work.kind), dict) and type(r[work.kind].get('id')) is int}
            if len(candidates) == 1:
                native = next(iter(candidates))
        raw = payload.get('title')
        if native and not raw:
            raw = await request_tvdb(providers, f'/{"movies" if work.kind == "movie" else "series"}/{native}/extended')
        if native:
            if not isinstance(raw, dict) or str(raw.get('id')) != str(native):
                raise ProviderError('identity_conflict')
            remotes = {r.get('sourceName'): str(r.get('id')) for r in raw.get('remoteIds') or []}
            imdb_ids = [value for value in [binding['imdb'], *binding['imdb_ids']] if value]
            if remotes.get('IMDB') and any(identity != remotes['IMDB'] for identity in imdb_ids):
                raise ProviderError('identity_conflict')
            if not remotes.get('IMDB') and imdb_ids and not binding['native']:
                raise ProviderError('identity_conflict')
        elif binding['native_ids']:
            raise ProviderError('identity_conflict')
        payload.update(native=native, title=raw, people=dict(payload.get('people') or {}))
        principal_ids = {str(c['contributor']['identities'][0]['external_id'])
                         for c in normalize_tvdb(raw, work.kind)['credits']
                         if c['role'] == 'actor' and c['attributes']['principal']} if raw else set()
        cast = sorted((r for r in (raw or {}).get('characters') or []
                       if r.get('type') == 3 and r.get('image')
                       and str(r.get('peopleId') or r.get('personId')) in principal_ids),
                      key=lambda r: r.get('sort') or 0)
        actor_ids = set(await db.scalars(select(CatalogueCredit.contributor_id).where(
            CatalogueCredit.work_id == work.id, CatalogueCredit.role == 'actor',
            principal_clause(CatalogueCredit, work.kind))))
        cast_ids = {str(r.get('peopleId') or r.get('personId') or '') for r in cast}
        mappings = {i.external_id: i.entity_id for i in await db.scalars(select(CatalogueIdentity).where(
            CatalogueIdentity.namespace == 'tvdb.person', CatalogueIdentity.external_id.in_(cast_ids)))}
        pending, calls, transient_error = False, 0, None
        for member in cast:
            pid = str(member.get('peopleId') or member.get('personId') or '')
            if not pid.isdecimal() or pid in payload['people'] or mappings.get(pid) in actor_ids:
                continue
            if calls >= person_limit:
                pending = True
                continue
            try:
                person = await request_tvdb(providers, '/people/' + pid + '/extended')
                if not isinstance(person, dict) or str(person.get('id')) != pid:
                    raise ProviderError('identity_conflict')
                payload['people'][pid] = person
            except ProviderError as error:
                if error.code != 'not_found':
                    transient_error = error
                    pending = True
                    break
                payload['people'][pid] = {}
            calls += 1
        # Some TVDB performers have only an IMDb identity. Resolve that exact ID
        # through TMDB instead of guessing from the name or role spelling.
        for pid, person in list(payload['people'].items()):
            if pid not in principal_ids:
                continue
            remotes=person.get('remoteIds') or []
            if person.get('_tmdb_resolved') or any(r.get('sourceName')=='TheMovieDB.com' for r in remotes):
                continue
            imdb=next((r.get('id') for r in remotes if r.get('sourceName')=='IMDB'),None)
            if not isinstance(imdb,str) or not re.fullmatch(r'nm\d+',imdb) or not getattr(providers,'tmdb_key',None):
                continue
            if transient_error or calls>=person_limit:
                pending=True
                continue
            calls+=1
            try:
                native_person=await resolve_imdb_person(providers,imdb)
                payload['people'][pid]={**person,'_tmdb_resolved':True,'remoteIds':[*remotes,
                    *([{'sourceName':'TheMovieDB.com','id':str(native_person)}] if native_person else [])]}
            except ProviderError as error:
                transient_error=error;pending=True
                break
        await catalogue.write_lock(db)
        await db.refresh(row, with_for_update=True)
        if row.lease_token != token:
            await db.commit()
            return {**result(row, 'deferred'), 'pending': True}
        await db.refresh(media, attribute_names=['tmdb_id', 'tvdb_id', 'imdb_id', 'media_type'], with_for_update=True)
        current = await screen_work(db, media)
        if current is None or current.id != work.id or await verified_binding(db, media, current) != binding:
            row.lease_token = row.lease_until = None
            await db.commit()
            return {**result(row, 'deferred'), 'pending': True}
        count, unmatched = 0, 0
        async with db.begin_nested():
            if native:
                await catalogue.bind_identity(db, work.id, 'tvdb.' + work.kind, str(native), 'tvdb',
                    {'basis': 'verified_title_remote_ids', 'imdb': binding['imdb']})
            for credit in normalize_tvdb({**(raw or {}), '_people': payload['people']}, work.kind)['credits'] if raw else []:
                if credit['role'] != 'actor' or not credit['attributes']['principal'] or not credit.get('character_image_url'):
                    continue
                # Artwork uses the existing TVDB/TMDB match (including the
                # verified IMDb lookup above). Leave IMDb ownership and any
                # required canonical merges to person reconciliation.
                artwork_ids = [i for i in credit['contributor']['identities'] if i['namespace'] != 'imdb.person']
                roots = {mapping.entity_id for identity in artwork_ids
                         if (mapping := await catalogue.resolve_identity(db, identity['namespace'], identity['external_id']))}
                if len(roots) != 1 or not roots <= actor_ids:
                    unmatched+=1
                    continue
                actor_id = next(iter(roots))
                for identity in artwork_ids:
                    await catalogue.bind_identity(db, actor_id, identity['namespace'], identity['external_id'], 'tvdb',
                        {'basis': 'verified_person_remote_ids'})
                old = await db.scalar(select(CatalogueCredit).where(CatalogueCredit.work_id == work.id,
                    CatalogueCredit.provider == 'tvdb', CatalogueCredit.source_key == credit['source_key']))
                if old and old.role != 'actor':
                    raise ProviderError('identity_conflict')
                if old and old.contributor_id != actor_id:
                    # Verified identity bridges leave historical credits on aliases.
                    # Compare their canonical actor before treating this as a conflict.
                    old_person = await db.get(CatalogueEntity, old.contributor_id)
                    canonical = await canonical_people(db, [old_person])
                    if canonical[old_person.id].id != actor_id:
                        raise ProviderError('identity_conflict')
                values = {k: credit[k] for k in ('role', 'role_label', 'character_label', 'character_image_url', 'source_key', 'position', 'attributes')}
                await catalogue.upsert(db, CatalogueCredit, {**values, 'work_id': work.id,
                    'contributor_id': actor_id, 'provider': 'tvdb'}, ['work_id', 'provider', 'source_key'], preserve_missing=True)
                count += 1
            await project_characters(db, work.id)
            row.payload = payload
            row.coverage = {'version': VERSION, 'pending': pending, 'images': count,
                'available_images':len(cast),'unmatched_images':unmatched,'matched_by': 'verified_actor_ids',
                'binding': await verified_binding(db, media, work)}
            row.fetched_at = now
            row.expires_at = None if pending else now + timedelta(days=7)
            row.next_attempt_at = now + timedelta(seconds=3) if pending else None
            row.error_code = transient_error.code if transient_error else None
            row.attempts = row.attempts + 1 if transient_error else 0
            if transient_error:
                row.next_attempt_at = now + timedelta(seconds=max(60 * 2 ** min(row.attempts,8), transient_error.retry_after or 0))
            if not pending:
                await publish_observation(db, media, work, row)
        state = 'deferred' if transient_error else 'partial' if pending else 'ready'
    except Exception as error:
        await db.rollback()
        await db.refresh(media)
        await db.refresh(work)
        await catalogue.write_lock(db)
        await db.refresh(row, with_for_update=True)
        if row.lease_token != token:
            await db.commit()
            return {**result(row, 'deferred'), 'pending': True}
        # Keep progress/last-good credits and publish a durable, redacted retry.
        row.payload = payload
        row.coverage = {**(row.coverage or {}), 'pending': True, 'version': VERSION, 'binding': binding}
        schedule_failure(row,error.code if isinstance(error,ProviderError) else 'unavailable',now,
                         work=work,retry_after=getattr(error,'retry_after',None),base_delay=120,max_delay=21600)
        state = 'deferred'
    row.lease_token = None
    row.lease_until = None
    await db.commit()
    return result(row, state)


async def backfill_character_art(db, providers, *, limit=10):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rows = list(await db.scalars(select(Media).outerjoin(MetadataSnapshot,
        (MetadataSnapshot.provider == 'tvdb') & (MetadataSnapshot.kind == KIND) &
        (MetadataSnapshot.external_id == Media.id.cast(String)))
        .where(Media.media_type.in_([MediaType.movie, MediaType.series]),
            select(CatalogueCredit.id).join(CatalogueLegacyLink, CatalogueLegacyLink.entity_id == CatalogueCredit.work_id)
                .where(CatalogueLegacyLink.media_id == Media.id, CatalogueCredit.role == 'actor').exists(),
            or_(MetadataSnapshot.id.is_(None), MetadataSnapshot.coverage['version'].as_integer().is_distinct_from(VERSION),
                MetadataSnapshot.expires_at.is_(None), MetadataSnapshot.expires_at <= now),
            or_(MetadataSnapshot.next_attempt_at.is_(None), MetadataSnapshot.next_attempt_at <= now),
            or_(MetadataSnapshot.lease_until.is_(None),MetadataSnapshot.lease_until<=now))
        .order_by(Media.id.desc()).limit(limit)))
    results = {'examined': len(rows), 'ready': 0, 'deferred': 0, 'images': 0}
    for media in rows:
        value = await fill_character_art(db, media, providers=providers)
        results['ready'] += value['state'] == 'ready'
        results['deferred'] += value['state'] in ('deferred', 'partial')
        results['images'] += value.get('images', 0)
    return results

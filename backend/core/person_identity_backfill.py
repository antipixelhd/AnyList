"""Resumable authoritative person bridges, including unlisted crew and actors."""
import asyncio
from datetime import UTC, datetime, timedelta
from sqlalchemy import case, exists, func, select
from core import catalogue, tvdb
from core.person_identities import verified_tvdb_person
from models.catalogue import ContributorSearch, CatalogueEntity, CatalogueIdentity

# Reinspect profiles processed before the IMDb bridge was available.
VERSION = 3


def candidate_query(now, limit, native=None, *, after=None, through=None):
    identity, person = CatalogueIdentity, CatalogueEntity
    query = select(identity.id, identity.external_id, identity.entity_id).join(person, person.id == identity.entity_id).where(
        person.kind == 'person', person.canonical_person_id.is_(None), identity.namespace == 'tvdb.person')
    if native:
        return query.where(identity.external_id == str(native))
    if after:
        query = query.where(identity.external_id > after)
    if through:
        query = query.where(identity.external_id <= through)
    attrs = person.attributes
    pending = query.add_columns(person.name).where(
        attrs['person_identity_version'].astext.is_distinct_from(str(VERSION)),
        func.coalesce(attrs['person_identity_attempted_at'].astext, '') < (now - timedelta(days=7)).isoformat(),
    ).order_by(identity.external_id).limit(max(limit, 500)).cte('pending').prefix_with('MATERIALIZED')
    # Only prioritize namesakes within this window. The root projection has
    # an indexed lower(name), unlike the full person table.
    summary = ContributorSearch
    collision = exists(select(1).select_from(summary).join(
        identity, identity.entity_id == summary.entity_id).where(
        summary.kind == 'person', summary.work_count > 0, identity.namespace == 'tmdb.person',
        func.lower(summary.name) == func.lower(pending.c.name), summary.entity_id != pending.c.entity_id,
    ).correlate(pending))
    return select(pending.c.id, pending.c.external_id, pending.c.entity_id).order_by(case((collision, 0), else_=1), pending.c.id).limit(limit)


async def backfill_person_identities(db, api_key, *, limit=50, native=None, after=None, through=None, http=None):
    now = datetime.now(UTC).replace(tzinfo=None)
    query = candidate_query(now, limit, native, after=after, through=through)
    rows = (await db.execute(query)).all() if api_key else []
    # The scheduler owns a dedicated session. Release its connection before
    # waiting for provider admission and network I/O.
    if http:
        await db.commit()
    result = {'examined':len(rows), 'bridged':0, 'aliases':0, 'unavailable':0, 'failed':0}
    semaphore = asyncio.Semaphore(6)

    async def fetch(identity):
        async with semaphore:
            try:
                async with asyncio.timeout(20):
                    if http:
                        async with http.lane('tvdb'):
                            return await tvdb.get_person(int(identity.external_id), api_key)
                    return await tvdb.get_person(int(identity.external_id), api_key)
            except Exception:
                return None

    replies = await asyncio.gather(*(fetch(row) for row in rows))
    if not rows:
        return result
    await catalogue.write_lock(db)
    for candidate, raw in zip(rows, replies):
        identity = await db.get(CatalogueIdentity, candidate.id, populate_existing=True)
        if (not identity or identity.namespace != 'tvdb.person'
                or identity.external_id != candidate.external_id or identity.entity_id != candidate.entity_id):
            result['failed'] += 1
            continue
        person = await db.get(CatalogueEntity, identity.entity_id)
        person.attributes = {**(person.attributes or {}), 'person_identity_attempted_at': now.isoformat()}
        if raw is None:
            result['failed'] += 1
            continue
        try:
            async with db.begin_nested():
                previous = identity.entity_id
                linked = await verified_tvdb_person(db, identity.external_id, raw)
                await db.refresh(identity)
                canonical = await db.get(CatalogueEntity, identity.entity_id)
                canonical.attributes = {**(canonical.attributes or {}), 'person_identity_version': VERSION,
                                        'person_identity_attempted_at': now.isoformat()}
                result['bridged'] += int(linked)
                result['aliases'] += int(previous != identity.entity_id)
                result['unavailable'] += int(not linked)
        except catalogue.IdentityConflict:
            result['failed'] += 1
    await db.commit()
    return result

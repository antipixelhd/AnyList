"""Resumable authoritative person bridges, including unlisted crew and actors."""
import asyncio
from datetime import datetime, timedelta
from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.orm import aliased
from core import catalogue, tvdb
from core.person_identities import verified_tvdb_person
from models.catalogue import CatalogueContributorSearch, CatalogueEntity, CatalogueIdentity

# Version 2 retries profiles that were inspected before TVDB exposed their
# authoritative cross-provider IDs.  This is deliberately a generation bump,
# rather than a name-based merge, so identities remain provider-verified.
VERSION = 2


async def backfill_person_identities(db, api_key, *, limit=50, native=None):
    now = datetime.utcnow()
    attrs = CatalogueEntity.attributes
    other_person = aliased(CatalogueEntity)
    other_identity = aliased(CatalogueIdentity)
    other_search = aliased(CatalogueContributorSearch)
    collision = exists(select(1).select_from(other_person).join(
        other_identity, other_identity.entity_id == other_person.id).join(
        other_search, other_search.entity_id == other_person.id).where(
        other_person.kind == 'person', other_person.canonical_person_id.is_(None),
        other_identity.namespace == 'tmdb.person', other_search.kind == 'person',
        other_search.work_count > 0,
        func.lower(other_person.name) == func.lower(CatalogueEntity.name),
        other_person.id != CatalogueEntity.id,
    ))
    query = select(CatalogueIdentity).join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id).where(
        CatalogueEntity.kind == 'person', CatalogueIdentity.namespace == 'tvdb.person',
        CatalogueIdentity.external_id == str(native) if native else or_(
            attrs['person_identity_version'].astext.is_(None), attrs['person_identity_version'].astext != str(VERSION)),
        True if native else or_(attrs['person_identity_attempted_at'].astext.is_(None),
                               attrs['person_identity_attempted_at'].astext < (now-timedelta(days=7)).isoformat()),
    # Resolve likely cross-provider splits before unrelated TVDB identities.
    # The collision only prioritizes the bounded provider lookup. It never
    # authorizes a merge without the TVDB profile's explicit remote ID.
    ).order_by(case((collision, 0), else_=1), CatalogueIdentity.id).limit(limit)
    rows = list(await db.scalars(query)) if api_key else []
    result = {'examined':len(rows), 'bridged':0, 'aliases':0, 'unavailable':0, 'failed':0}
    semaphore = asyncio.Semaphore(6)

    async def fetch(identity):
        async with semaphore:
            try:
                async with asyncio.timeout(20):
                    return await tvdb.get_person(int(identity.external_id), api_key)
            except Exception:
                return None

    replies = await asyncio.gather(*(fetch(row) for row in rows))
    if not rows:
        return result
    await catalogue.write_lock(db)
    for identity, raw in zip(rows, replies):
        await db.refresh(identity)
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

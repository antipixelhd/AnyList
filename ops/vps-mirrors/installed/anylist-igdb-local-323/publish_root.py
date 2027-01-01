"""Private IGDB root-publication rehearsal, scoped to native-safe admissions."""
from core.catalogue import IdentityConflict, ingest_document, resolve_identity, write_lock
from core.catalogue_normalize import document, normalize_igdb
from models.catalogue import CatalogueEntity

from audit import scope

ELIGIBLE = frozenset({'existing_native','new_native','new_native_with_steam'})


async def publish_root(db, raw, decision):
    if decision not in ELIGIBLE or scope(raw) != 'eligible':
        raise ValueError('IGDB root was not admitted')
    await write_lock(db)
    work = normalize_igdb(raw)['work']
    await validate_root(db, raw, decision, work)
    # Dependency publication follows its own reconciliation. This rehearsal
    # proves root identity, protected fields, and ordinary local detail reads.
    return await ingest_document(db, document(work), 'igdb')


async def validate_root(db, raw, decision, work):
    native = str(raw['id'])
    binding = await resolve_identity(db, 'igdb.game', native)
    if decision == 'existing_native' and not binding:
        raise IdentityConflict('Expected IGDB identity disappeared')
    if binding:
        entity = await db.get(CatalogueEntity, binding.entity_id)
        if entity is None or entity.kind != 'game':
            raise IdentityConflict('Native identity does not resolve to a game')
    # The rehearsal binds an existing exact IGDB ID, or creates one from a new
    # native. Keep Steam evidence for verified matches and defer shared claims.
    for ref in work['identities']:
        if ref['namespace'] != 'steam.app':
            continue
        cross = await resolve_identity(db, ref['namespace'], ref['external_id'])
        if cross and (not binding or cross.entity_id != binding.entity_id):
            raise IdentityConflict('Steam ownership differs from the native game')
    return binding

"""Project explicit mirror links between independent works. Never create or rebind identities."""
from collections import Counter

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert

from core import catalogue
from core.igdb_editions import edition_links as edition_links, identifier as identifier
from core.game_types import mobile_only
from models.catalogue import CatalogueEntity as E, CatalogueIdentity as I, CatalogueRelationship as R


async def publish_editions(db, links, apply):
    stats = Counter()
    if not links:
        return stats
    if apply:
        await catalogue.write_lock(db)
    natives = {gid for child, parent, _ in links for gid in (child, parent)}
    works = {native: (cid, attrs) for native, cid, attrs in (await db.execute(
        select(I.external_id, E.id, E.attributes).join(E, E.id == I.entity_id).where(
            I.namespace == 'igdb.game', I.external_id.in_(natives), E.kind == 'game')
    )).all() if str(attrs.get('igdb_id') or native) == native}
    pairs = {}
    for child, parent, kind in links:
        if child not in works or parent not in works:
            continue
        source, attrs = works[child]
        target, _ = works[parent]
        proof = attrs.get('igdb_parent_game') or (attrs.get('igdb_edition_sources') or {}).get('parent_igdb_id')
        if (source == target or attrs.get('game_class') != kind or mobile_only(attrs)
                or attrs.get('version_parent') or (proof and str(proof) != parent)):
            continue
        pairs[source, target] = (kind, links[child, parent, kind])
    if not pairs:
        return stats
    existing = set((await db.execute(select(R.source_id, R.target_id).where(
        R.provider == 'igdb', R.relation == 'version', tuple_(R.source_id, R.target_id).in_(pairs)
    ))).all())
    rows = []
    for (source, target), (kind, dates) in sorted(pairs.items()):
        if (source, target) in existing:
            continue
        stats['new_' + kind] += 1
        rows.append(dict(source_id=source, target_id=target, provider='igdb', relation='version',
                         attributes={'edition_type': kind, 'source_active': True, 'mirror_edition': True, **dates}))
    if apply and rows:
        await db.execute(insert(R).values(rows).on_conflict_do_nothing(constraint='uq_catalogue_relationship'))
    return stats

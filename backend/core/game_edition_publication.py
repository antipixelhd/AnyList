"""Project explicit mirror links between independent works. Never create or rebind identities."""
import json
from collections import Counter

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert

from core import catalogue
from core.game_release_dates import timestamp_day
from core.game_types import EDITION_FIELDS, igdb_game_class, mobile_only
from models.catalogue import CatalogueEntity as E, CatalogueIdentity as I, CatalogueRelationship as R


def identifier(value):
    value = value.get('id') if isinstance(value, dict) else value
    return value if type(value) is int and value > 0 else None


def edition_links(capture, inbox, ids, *, children_only=False):
    """Use current child evidence even when discovery starts from an older base list."""
    games = {}

    def game(gid):
        if gid in games:
            return games[gid]
        obs = inbox.execute("SELECT blocked,scope,data FROM observation WHERE endpoint='games' AND native=?",
                            (gid,)).fetchone()
        if obs and (obs[0] or obs[1] == 'excluded'):
            games[gid] = {}
        else:
            row = capture.execute('SELECT facts FROM games WHERE id=?', (gid,)).fetchone()
            raw = json.loads(row[0]) if row else {}
            if obs:
                raw.update(json.loads(obs[2]))
            games[gid] = raw
        return games[gid]

    links = {}

    def record(child, parent, kind):
        evidence = {}
        for gid, field in ((child, 'edition_day'), (parent, 'original_day')):
            day = timestamp_day(game(gid).get('first_release_date'))
            if day:
                evidence[field] = day.isoformat()
        links[str(child), str(parent), kind] = evidence

    for gid in ids:
        raw = game(gid)
        if not raw or raw.get('version_parent'):
            continue
        kind = igdb_game_class(raw)
        parent = identifier(raw.get('parent_game'))
        if (kind in EDITION_FIELDS.values() and parent and parent != gid and not mobile_only(raw)
                and game(parent) and not game(parent).get('version_parent')):
            record(gid, parent, kind)
        if children_only:
            continue
        for field, expected in EDITION_FIELDS.items():
            for item in raw.get(field) or ():
                child = identifier(item)
                if not child or child == gid:
                    continue
                candidate = game(child)
                if (igdb_game_class(candidate) == expected and not candidate.get('version_parent')
                        and not mobile_only(candidate) and identifier(candidate.get('parent_game')) in (None, gid)):
                    record(child, gid, expected)
    return links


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

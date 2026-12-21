"""Bridge contributors only through explicit authoritative provider identifiers."""
import re
from sqlalchemy import select, update
from models.catalogue import CatalogueEntity, CatalogueIdentity


def tvdb_person_ids(raw):
    # Reject ambiguous profiles, even if a different namespace looks usable.
    ids = {}
    for row in raw.get('remoteIds') or ():
        if not isinstance(row, dict):
            continue
        source, native = row.get('sourceName'), str(row.get('id', ''))
        if source == 'TheMovieDB.com' and re.fullmatch(r'[0-9]{1,10}', native) and 0 < int(native) <= 2147483647:
            namespace, native = 'tmdb.person', str(int(native))
        elif source in ('IMDB', 'IMDb') and re.fullmatch(r'nm[0-9]{1,198}', native):
            namespace = 'imdb.person'
        else:
            continue
        if ids.setdefault(namespace, native) != native:
            return {}
    return ids


async def canonical_people(db, people, *, lightweight=False):
    def target(person):
        return getattr(person, 'canonical_person_id', None) or getattr(person, 'canonical_company_id', None)
    ids = {target(person) for person in people if target(person)}
    statement = select(CatalogueEntity).where(CatalogueEntity.id.in_(ids))
    if lightweight:
        from sqlalchemy.orm import load_only
        statement = statement.options(load_only(CatalogueEntity.id,CatalogueEntity.kind,CatalogueEntity.name,
            CatalogueEntity.image_url,CatalogueEntity.canonical_person_id,CatalogueEntity.canonical_company_id))
    roots = {person.id: person for person in await db.scalars(statement)} if ids else {}
    return {person.id: roots.get(target(person), person) for person in people}


async def reconcile_person_identities(db, identities, source):
    if source=='wikidata':
        await reconcile_wikidata_person(db,identities)
        return
    if source=='tmdb':
        pairs={item['namespace']:str(item['external_id']) for item in identities}
        if len(pairs)!=len(identities) or set(pairs)!={'tmdb.person','imdb.person'}:return
        from core import catalogue
        for namespace,native in pairs.items():catalogue.validate_identity(namespace,native,'person')
        await catalogue.write_lock(db)
        mappings={row.namespace:row for row in await db.scalars(select(CatalogueIdentity).where(
            ((CatalogueIdentity.namespace=='tmdb.person')&(CatalogueIdentity.external_id==pairs['tmdb.person']))|
            ((CatalogueIdentity.namespace=='imdb.person')&(CatalogueIdentity.external_id==pairs['imdb.person']))))}
        tmdb,imdb=mappings.get('tmdb.person'),mappings.get('imdb.person')
        if tmdb and imdb and tmdb.entity_id!=imdb.entity_id:
            await merge_contributor_alias(db,await db.get(CatalogueEntity,imdb.entity_id),
                await db.get(CatalogueEntity,tmdb.entity_id),'tmdb','person','canonical_person_id')
        return
    if source == 'tvdb' and len(identities) > 1:
        await reconcile_tvdb_person(db, identities)


async def reconcile_tvdb_person(db, identities):
    from core import catalogue
    from sqlalchemy import tuple_

    pairs = {item['namespace']: catalogue.validate_identity(item['namespace'], item['external_id'], 'person')
             for item in identities}
    if (len(pairs) != len(identities) or 'tvdb.person' not in pairs
            or not pairs.keys() <= {'tvdb.person', 'tmdb.person', 'imdb.person'}):
        raise catalogue.IdentityConflict('Invalid TVDB person bridge')
    await catalogue.write_lock(db)
    mappings = {row.namespace: row.entity_id for row in await db.scalars(select(CatalogueIdentity).where(
        tuple_(CatalogueIdentity.namespace, CatalogueIdentity.external_id).in_(list(pairs.items()))))}
    if not mappings:
        return
    # An unclaimed remote ID can still contradict an existing binding.
    priority = ('tmdb.person', 'imdb.person', 'tvdb.person')
    for row in await db.scalars(select(CatalogueIdentity).where(
            CatalogueIdentity.entity_id.in_(set(mappings.values())), CatalogueIdentity.namespace.in_(priority))):
        if pairs.setdefault(row.namespace, row.external_id) != row.external_id:
            raise catalogue.IdentityConflict('TVDB profile contradicts an existing person identifier')
        mappings[row.namespace] = row.entity_id
    root_id = next(mappings[key] for key in priority if key in mappings)
    for alias_id in set(mappings.values()) - {root_id}:
        await merge_contributor_alias(db, await db.get(CatalogueEntity, alias_id),
            await db.get(CatalogueEntity, root_id), 'tvdb', 'person', 'canonical_person_id')


async def reconcile_company_identities(db, identities, source):
    await reconcile_contributor_identities(db, identities, source, 'organization', 'company', 'canonical_company_id')


async def reconcile_wikidata_person(db,identities):
    from core import catalogue
    pairs={item['namespace']:str(item['external_id']) for item in identities}
    if len(pairs)!=len(identities) or 'wikidata.item' not in pairs or not set(pairs)<={'wikidata.item','tmdb.person','imdb.person'}:
        return
    for namespace,native in pairs.items():catalogue.validate_identity(namespace,native,'person')
    await catalogue.write_lock(db)
    from sqlalchemy import tuple_
    mappings=list((await db.execute(select(CatalogueIdentity,CatalogueEntity).join(
        CatalogueEntity,CatalogueEntity.id==CatalogueIdentity.entity_id).where(
            tuple_(CatalogueIdentity.namespace,CatalogueIdentity.external_id).in_(list(pairs.items()))))).all())
    roots={identity.namespace:person for identity,person in mappings}
    root=next((roots[namespace] for namespace in ('tmdb.person','imdb.person','wikidata.item') if namespace in roots),None)
    if root is None:return
    for alias in {person.id:person for _,person in mappings}.values():
        if alias.id!=root.id:await merge_contributor_alias(db,alias,root,'wikidata','person','canonical_person_id')


async def reconcile_contributor_identities(db, identities, source, kind, namespace_kind, alias_field):
    from core import catalogue
    if source != 'tvdb':
        return
    pairs = {i['namespace']: str(i['external_id']) for i in identities}
    tvdb_ns, tmdb_ns = f'tvdb.{namespace_kind}', f'tmdb.{namespace_kind}'
    if set(pairs) != {tvdb_ns, tmdb_ns} or len(identities) != 2:
        return
    for namespace, native in pairs.items():
        catalogue.validate_identity(namespace, native, kind)
    await catalogue.write_lock(db)
    mappings = {i.namespace: i for i in await db.scalars(select(CatalogueIdentity).where(
        ((CatalogueIdentity.namespace == tvdb_ns) & (CatalogueIdentity.external_id == pairs[tvdb_ns])) |
        ((CatalogueIdentity.namespace == tmdb_ns) & (CatalogueIdentity.external_id == pairs[tmdb_ns]))))}
    tvdb = mappings.get(tvdb_ns)
    tmdb = mappings.get(tmdb_ns)
    if not tvdb or not tmdb or tvdb.entity_id == tmdb.entity_id:
        return
    alias = await db.get(CatalogueEntity, tvdb.entity_id)
    root = await db.get(CatalogueEntity, tmdb.entity_id)
    await merge_contributor_alias(db,alias,root,source,kind,alias_field)


async def merge_contributor_alias(db,alias,root,source,kind,alias_field):
    from core import catalogue
    if alias.kind != kind or root.kind != kind or getattr(alias, alias_field) or getattr(root, alias_field):
        raise catalogue.IdentityConflict('Contributor bridge has an invalid root')
    identifiers = list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id.in_((alias.id, root.id)))))
    for namespace in {i.namespace for i in identifiers}:
        if len({i.external_id for i in identifiers if i.namespace == namespace}) > 1:
            raise catalogue.IdentityConflict('Contributor bridge contradicts existing provider identifiers')
    # Preserve edited fields rather than silently choosing between incompatible edits.
    for field in set(alias.protected_fields or []) | set(root.protected_fields or []):
        def value(person):
            return (person.attributes or {}).get(field[11:]) if field.startswith('attributes.') else getattr(person, field, None)
        if field in (alias.protected_fields or []) and field in (root.protected_fields or []) and value(alias) != value(root):
            raise catalogue.IdentityConflict('Contributor bridge has conflicting protected fields')
        if field in (alias.protected_fields or []):
            if field.startswith('attributes.'):
                root.attributes = {**(root.attributes or {}), field[11:]: value(alias)}
            else:
                setattr(root, field, value(alias))
            root.protected_fields = sorted(set(root.protected_fields or []) | {field})
    values = {field: getattr(alias, field) for field in ('description', 'image_url') if not catalogue.has_value(getattr(root, field))}
    values['attributes'] = {key: value for key, value in (alias.attributes or {}).items() if not catalogue.has_value((root.attributes or {}).get(key))}
    catalogue.merge_fields(root, values, source)
    if (kind == 'organization' or source in ('wikidata', 'tvdb')) and 'attributes.also_known_as' not in (root.protected_fields or []):
        root.attributes = {**(root.attributes or {}), 'also_known_as': sorted(set(
            [alias.name, *(alias.attributes or {}).get('also_known_as', []),
             *(root.attributes or {}).get('also_known_as', [])]))}
    setattr(alias, alias_field, root.id)
    await db.execute(update(CatalogueEntity).where(getattr(CatalogueEntity, alias_field) == alias.id).values(**{alias_field: root.id}))
    await db.execute(update(CatalogueIdentity).where(CatalogueIdentity.entity_id == alias.id).values(entity_id=root.id))
    await db.flush()


async def verified_tvdb_person(db, native, raw):
    from core import catalogue
    if not isinstance(raw, dict) or str(raw.get('id')) != str(native):
        raise catalogue.IdentityConflict('Provider person identity mismatch')
    remote = tvdb_person_ids(raw)
    if not remote:
        return False
    identities = [{'namespace': 'tvdb.person', 'external_id': str(native)}]
    identities.extend({'namespace': ns, 'external_id': value} for ns, value in remote.items())
    await catalogue.write_lock(db)
    mapping = await catalogue.resolve_identity(db, 'tvdb.person', str(native))
    if not mapping:
        return False
    async with db.begin_nested():
        await reconcile_tvdb_person(db, identities)
        await db.refresh(mapping)
        for namespace, value in remote.items():
            await catalogue.bind_identity(db, mapping.entity_id, namespace, value, 'tvdb', {'tvdb_person': str(native)})
    return True


async def verified_tmdb_person(db,native,raw):
    """Reuse an already requested provider profile, never a name-search match."""
    from core import catalogue
    if not isinstance(raw,dict) or str(raw.get('id'))!=str(native):
        raise catalogue.IdentityConflict('Provider person identity mismatch')
    imdb=raw.get('imdb_id');name=raw.get('name')
    if not isinstance(imdb,str) or not re.fullmatch(r'nm[0-9]+',imdb) or not isinstance(name,str) or not name.strip():return None
    identities=[{'namespace':'tmdb.person','external_id':str(native)},
        {'namespace':'imdb.person','external_id':imdb}]
    from core.person_portrait import tmdb_path
    path = tmdb_path(raw.get('profile_path'))
    artwork = 'https://image.tmdb.org/t/p/w185' + path if path else None
    async with db.begin_nested():
        await catalogue.write_lock(db)
        row=await catalogue.upsert_entity(db,{'kind':'person','name':name,'identities':identities,
            **({'image_url':artwork} if artwork else {}),'attributes':{'imdb_id':imdb}},'tmdb')
    return row


async def verified_reference_person(db, native, raw, proof):
    """Publish corroborated evidence without inventing a TMDB-supplied IMDb ID."""
    from core import catalogue
    if (proof.get('imdb_id') != native or proof.get('tmdb_id') != raw.get('id')
            or proof.get('method') not in ('direct_identifiers', 'birth_reference')
            or proof.get('method') == 'birth_reference' and proof.get('corroboration') not in (
                'full_birthdate', 'exact_work_ids_and_specific_characters')):
        raise catalogue.IdentityConflict('Invalid corroborated person evidence')
    identities = [{'namespace': 'tmdb.person', 'external_id': str(raw['id'])},
        {'namespace': 'imdb.person', 'external_id': native},
        {'namespace': 'wikidata.item', 'external_id': proof['wikidata_id']}]
    async with db.begin_nested():
        await catalogue.write_lock(db)
        row = await catalogue.upsert_entity(db, {'kind': 'person', 'name': raw['name'],
            'identities': identities}, 'wikidata')
        # Existing authoritative/reviewed bindings retain their original proof.
        for identity in await db.scalars(select(CatalogueIdentity).where(
                CatalogueIdentity.entity_id == row.id,
                CatalogueIdentity.namespace.in_(('wikidata.item', 'tmdb.person', 'imdb.person')))):
            if identity.source == 'wikidata' and not (identity.evidence or {}).get('corroborated_person'):
                identity.evidence = {**(identity.evidence or {}), 'corroborated_person': proof}
    return row

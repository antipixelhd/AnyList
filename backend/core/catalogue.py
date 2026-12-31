"""Canonical identity resolution and resumable metadata ingestion.

Provider calls happen before catalogue writes. Only authoritative provider
cross-references (or an administrator's reviewed binding) link identities.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import defer

from models.catalogue import (
    CatalogueEntity,
    CatalogueIdentity,
    CatalogueLegacyLink,
    CatalogueShowLink,
    CatalogueCredit,
    CatalogueRelationship,
    CharacterAppearance,
    CharacterPerformance,
    BookEdition,
    GameRelease,
    MetadataSnapshot,
    SteamPriceSnapshot,
)
from .catalogue_normalize import GAME_ARTWORK_VERSION, NAMESPACE_KINDS, PRIMARY, identity, document, image
from .catalogue_providers import IGDB_ARTWORK_FIELDS, ProviderError
from .artwork_freshness import artwork_expiry, cache_time
from .enrichment_retry import (CONTENT_FAILURES, schedule_failure, pause_unused,
    retain_demand, release_context, requested_coverage, public_coverage)


class IdentityConflict(Exception):
    pass


def validate_identity(namespace, external_id, kind=None):
    kinds = NAMESPACE_KINDS.get(namespace)
    if not kinds or not external_id or len(str(external_id)) > 200:
        raise IdentityConflict("Invalid identity namespace or identifier")
    if kind and kind not in kinds:
        raise IdentityConflict("Identity namespace has a different entity kind")
    external_id = str(external_id).strip()
    if not external_id:
        raise IdentityConflict("Empty external identifier")
    if namespace.startswith(("tmdb.", "tvdb.", "hardcover.", "igdb.")) or namespace in (
        "steam.app",
        "rawg.game",
        "rawg.developer",
        "rawg.publisher",
    ):
        if not external_id.isdigit() or int(external_id) <= 0:
            raise IdentityConflict("Expected a positive provider identifier")
        external_id = str(int(external_id))
    if namespace == "imdb.title":
        import re

        if not re.fullmatch(r"tt[0-9]+", external_id):
            raise IdentityConflict("Invalid IMDb title identifier")
    if namespace in ('imdb.person','wikidata.item'):
        import re
        if not re.fullmatch(r'nm[0-9]+' if namespace=='imdb.person' else r'Q[1-9][0-9]*',external_id):
            raise IdentityConflict('Invalid contributor or Wikidata identifier')
    if namespace.startswith("isbn."):
        from .catalogue_normalize import isbn

        external_id = isbn(external_id, int(namespace.split(".")[1]))
        if not external_id:
            raise IdentityConflict("Invalid ISBN checksum")
    if namespace.startswith("openlibrary."):
        import re

        suffix = {
            "openlibrary.book": "W",
            "openlibrary.edition": "M",
            "openlibrary.author": "A",
        }[namespace]
        if not re.fullmatch(r"OL[1-9][0-9]*" + suffix, external_id):
            raise IdentityConflict("Invalid Open Library identifier")
    return external_id


async def write_lock(db):
    # A small catalogue uses one short write lane. This also prevents races
    # between imports with disjoint native IDs but a common authoritative ID.
    transaction = db.sync_session.get_transaction()
    if transaction is not None and db.info.get('catalogue_write_transaction') is transaction:
        return
    await db.execute(text("SELECT pg_advisory_xact_lock(735903601)"))
    # Rolling back a savepoint releases any locks taken in that savepoint.
    if not db.in_nested_transaction():
        db.info['catalogue_write_transaction'] = db.sync_session.get_transaction()


async def resolve_identity(db, namespace, external_id):
    external_id = validate_identity(namespace, external_id)
    return (
        await db.execute(
            select(CatalogueIdentity).where(
                CatalogueIdentity.namespace == namespace,
                CatalogueIdentity.external_id == external_id,
            )
        )
    ).scalar_one_or_none()


async def bind_identity(db, entity_id, namespace, external_id, source, evidence=None):
    entity = await db.get(CatalogueEntity, entity_id)
    if not entity:
        raise IdentityConflict("Unknown canonical entity")
    external_id = validate_identity(namespace, external_id, entity.kind)
    previous = await resolve_identity(db, namespace, external_id)
    if previous:
        if previous.entity_id != entity_id:
            raise IdentityConflict(
                "Identifier already belongs to another entity; review before merging"
            )
        return previous
    row = identity_row(entity, namespace, external_id, source, evidence)
    db.add(row)
    await db.flush()
    return row


def identity_row(entity, namespace, external_id, source, evidence):
    if namespace=='imdb.title' and entity.kind=='game':
        from core.game_title_match import valid_binding_evidence
        supported=source in ('reviewed','wikidata') or source=='matched' and valid_binding_evidence(evidence or {},external_id)
        if not supported or (evidence or {}).get('title_type')!='videoGame':
            raise IdentityConflict('Game IMDb identity requires verified or reviewed videoGame evidence')
    return CatalogueIdentity(
        entity_id=entity.id,
        namespace=namespace,
        external_id=external_id,
        source=source,
        evidence=evidence or {},
    )


def source_rank(kind, source):
    if source in ("manual", "reviewed"):
        return 1000
    if source == "legacy":
        return 200
    if source == 'imdb':
        return 5  # Credit/person enrichment must preserve richer primary metadata.
    if source == 'imdb_dataset':
        return 1
    if source == PRIMARY.get(kind):
        return 100
    if source == "rawg":
        return 20
    if source == 'wikidata':
        return 30
    if source == "openlibrary":
        return 60
    return 80


def placeholder_name(values):
    return values.get("name") in {
        f"{x['namespace']}:{x['external_id']}" for x in values.get("identities", [])
    }


def preferred_person_portrait(row, value, source):
    """Prefer a responsive TMDB portrait over a known provider fallback."""
    fallback = (row.field_sources or {}).get('image_url')
    prefix = {'tvdb': 'https://artworks.thetvdb.com/',
              'imdb': 'https://m.media-amazon.com/images/',
              'imdb_dataset': 'https://m.media-amazon.com/images/'}.get(fallback)
    return (row.kind == 'person' and source == 'tmdb' and isinstance(value, str)
            and value.startswith('https://image.tmdb.org/t/p/')
            and prefix is not None and (row.image_url or '').startswith(prefix)
            and 'image_url' not in (row.protected_fields or []))


def older_wikidata(row,values,source):
    incoming=(values.get('attributes') or {}).get('wikidata_revision')
    current=(row.attributes or {}).get('wikidata_revision')
    return source=='wikidata' and all(isinstance(value,int) and not isinstance(value,bool) for value in (incoming,current)) and incoming<current


def merge_fields(row, values, source):
    if older_wikidata(row,values,source):
        return
    sources = dict(row.field_sources or {})
    protected = set(row.protected_fields or [])
    for field in ("name", "description", "image_url"):
        value = values.get(field)
        if (
            not value
            or field in protected
            or (field == "name" and placeholder_name(values))
        ):
            continue
        old = getattr(row, field)
        old_source = sources.get(field)
        if (field == 'image_url' and row.kind == 'person' and source == 'tvdb'
                and (old or '').startswith('https://image.tmdb.org/t/p/')):
            continue
        placeholder = field == "name" and ":" in (old or "") and not old_source
        if (
            not old
            or placeholder
            or (field == 'image_url' and preferred_person_portrait(row, value, source))
            or (
                old_source
                and source_rank(row.kind, source) >= source_rank(row.kind, old_source)
            )
        ):
            if old != value:
                setattr(row, field, value)
            sources[field] = source
    attrs = dict(row.attributes or {})
    incoming_attrs = values.get("attributes") or {}
    if row.kind in ('movie', 'series'):
        from core.catalogue_normalize import normalize_screen_attributes
        incoming_attrs = normalize_screen_attributes(incoming_attrs)
    from core.game_release_dates import KEYS as RELEASE_KEYS, merge_release
    release_source=sources.get('attributes.release_date')
    release_handled = row.kind in ('game','release') and merge_release(
        attrs,sources,protected,incoming_attrs,source,
        rank_allowed=not release_source or source_rank(row.kind,source)>=source_rank(row.kind,release_source))
    for key, value in incoming_attrs.items():
        if release_handled and key in RELEASE_KEYS:
            continue
        field = "attributes." + key
        old_source = sources.get(field)
        # IGDB only emits this projection when it has source images to filter.
        clear_igdb_artwork = (value == [] and row.kind == 'game' and source == old_source == 'igdb'
                              and key in ('artwork', 'scene_artwork')
                              and 'artwork_policy_version' in incoming_attrs)
        if (
            value is None
            or (value == [] and not clear_igdb_artwork and not (
                key == 'aliases' and row.kind in ('movie', 'series') and source == old_source == 'tvdb'))
            or value == {}
            or value == ""
            or field in protected
        ):
            continue
        if attrs.get(key) is None or (
            old_source
            and source_rank(row.kind, source) >= source_rank(row.kind, old_source)
        ):
            attrs[key] = value
            sources[field] = source
    if row.attributes != attrs:
        row.attributes = attrs
    if row.field_sources != sources:
        row.field_sources = sources


async def upsert_entity(db, values, source):
    ids = values.get("identities") or []
    if not ids:
        raise IdentityConflict("Canonical records require an identity")
    if values['kind'] == 'person':
        from core.person_identities import reconcile_person_identities
        await reconcile_person_identities(db, ids, source)
    elif values['kind'] == 'organization':
        from core.person_identities import reconcile_company_identities
        await reconcile_company_identities(db, ids, source)
    keys = []
    for x in ids:
        keys.append((x['namespace'], validate_identity(x['namespace'], x['external_id'], values['kind'])))
    found = {(mapping.namespace, mapping.external_id): mapping for mapping in await db.scalars(
        select(CatalogueIdentity).where(tuple_(CatalogueIdentity.namespace, CatalogueIdentity.external_id).in_(keys)))}
    matches = {mapping.entity_id for mapping in found.values()}
    if len(matches) > 1:
        raise IdentityConflict(
            "Provider cross-references disagree with existing mappings"
        )
    if matches:
        row = await db.get(CatalogueEntity, matches.pop())
        if row.kind != values["kind"]:
            raise IdentityConflict(
                "Provider cross-reference has a different entity kind"
            )
    else:
        row = CatalogueEntity(
            kind=values["kind"],
            name=values["name"],
            attributes={},
            field_sources={} if placeholder_name(values) else {"name": source},
            protected_fields=[],
        )
    merge_fields(row, values, source)
    if row.id is None:
        db.add(row)
        await db.flush()
    transaction = db.sync_session.get_transaction()
    locked = transaction is not None and db.info.get('catalogue_write_transaction') is transaction
    pending = []
    for namespace, native in keys:
        if locked:
            # The transaction's catalogue lock fences identity changes, so the
            # batch lookup remains authoritative through this publication.
            if (namespace, native) not in found:
                mapping = identity_row(row, namespace, native, source, {'cross_reference': ids[0]})
                found[(namespace, native)] = mapping
                pending.append(mapping)
        else:
            # Standalone callers without the outer write lane retain a fresh
            # ownership check, including savepoints whose locks can roll back.
            await bind_identity(db, row.id, namespace, native, source, {'cross_reference': ids[0]})
    if pending:
        db.add_all(pending)
        await db.flush()
    return row


def has_value(value):
    return value is not None and value != "" and value != [] and value != {}


async def upsert(db, model, values, keys, preserve_missing=False):
    if preserve_missing:
        values = {k: v for k, v in values.items() if k in keys or has_value(v)
                  or (model is CatalogueCredit and k == "screen_character_id")}
        if "attributes" in values:
            values["attributes"] = {
                k: v for k, v in values["attributes"].items() if has_value(v)
            }
    insert_values = (
        {"role": "contributor", **values} if model is CatalogueCredit else values
    )
    statement = insert(model).values(**insert_values)
    update = {k: statement.excluded[k] for k in values if k not in keys}
    if preserve_missing and "attributes" in update:
        update["attributes"] = model.attributes.op("||")(statement.excluded.attributes)
    if update:
        statement = statement.on_conflict_do_update(index_elements=keys, set_=update)
    else:
        statement = statement.on_conflict_do_nothing(index_elements=keys)
    row = (await db.scalars(statement.returning(model),
                            execution_options={"populate_existing": True})).one_or_none()
    if row is not None:
        return row
    return (
        await db.execute(
            select(model).where(*(getattr(model, k) == values[k] for k in keys)).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def screen_work_identities(db, work, provider):
    """Keep the typed TMDB work when IMDb groups different media kinds together.

    Called under the catalogue write lock. Preserve the raw snapshot and the
    existing IMDb owner. Same-kind disputes still require reconciliation.
    """
    kind = work['kind']
    ids = work.get('identities') or []
    if provider != 'tmdb' or kind not in ('movie', 'series'):
        return work
    claims = [i for i in ids if i['namespace'] == 'imdb.title']
    if len(claims) != 1 or sum(i['namespace'] == f'tmdb.{kind}' for i in ids) != 1:
        return work
    native = validate_identity('imdb.title', claims[0]['external_id'], kind)
    owner = await db.scalar(select(CatalogueEntity.kind).join(
        CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id
    ).where(CatalogueIdentity.namespace == 'imdb.title', CatalogueIdentity.external_id == native))
    if owner in ('game', 'movie', 'series') and owner != kind:
        return {**work, 'identities': [i for i in ids if i['namespace'] != 'imdb.title']}
    return work


async def ingest_document(db, doc, provider, *, entities=None, project_screen_roles=True):
    await write_lock(db)
    if provider == 'tmdb':
        doc = {**doc, 'work': await screen_work_identities(db, doc['work'], provider)}
    if doc["work"]["kind"] == "book":
        # A verified ISBN identifies an edition, whose existing parent identifies
        # the work. Disagreeing native work/edition mappings require review.
        roots = set()
        evidence = []
        for edition in doc["editions"]:
            for x in edition["entity"]["identities"]:
                mapping = await resolve_identity(db, x["namespace"], x["external_id"])
                old = await db.get(BookEdition, mapping.entity_id) if mapping else None
                if old:
                    roots.add(old.work_id)
                    evidence.append(x)
        for x in doc["work"]["identities"]:
            mapping = await resolve_identity(db, x["namespace"], x["external_id"])
            if mapping:
                roots.add(mapping.entity_id)
        if len(roots) > 1:
            raise IdentityConflict(
                "Book edition and work mappings disagree; review before merging"
            )
        if roots:
            for x in doc["work"]["identities"]:
                await bind_identity(
                    db,
                    next(iter(roots)),
                    x["namespace"],
                    x["external_id"],
                    provider,
                    {"edition_cross_references": evidence},
                )
    work = await upsert_entity(db, doc["work"], provider)
    if older_wikidata(work,doc['work'],provider):
        return work
    if work.kind not in ("movie", "series", "game", "book", "person"):
        raise IdentityConflict("Invalid catalogue work kind")
    if provider == 'igdb' and work.kind == 'game':
        from core.steam_redirects import publish_store_replacement
        await publish_store_replacement(db, work, doc['work']['identities'])
    if provider == 'igdb' and work.kind == 'game' and doc.get('edition_steam_bundle'):
        from core.game_edition_sources import ingest_steam_bundle
        await ingest_steam_bundle(db, doc['edition_steam_bundle'])
    if provider == 'igdb' and work.kind == 'game' and doc['work']['attributes'].get('igdb_works_bundle'):
        from core.game_edition_sources import publish_bundle_alias
        await publish_bundle_alias(db, work)
    if provider == 'igdb' and work.kind == 'game' and 'release_bundle' in doc:
        from core.game_release_bundles import publish
        await publish(db, work, doc['release_bundle'])
    from core.catalogue_batch import DocumentEntities, write_credits
    entities = entities or DocumentEntities(db, provider)
    source_credits = [c for c in doc['credits'] if not c.get('edition_identity')]
    await entities.preload([c['contributor'] for c in source_credits])
    credit_rows = []
    for c in source_credits:
        person = await entities.get(c['contributor'])
        if person.kind not in ('person', 'organization'):
            raise IdentityConflict('Credits require a person or organization')
        credit_rows.append({
            'work_id': work.id, 'contributor_id': person.id, 'provider': provider,
            'source_key': str(c['source_key'])[:200], 'role': c['role'],
            'role_label': c.get('role_label'), 'character_label': c.get('character_label'),
            'character_image_url': c.get('character_image_url'), 'scope': c.get('scope', 'title'),
            'position': c.get('position'), 'attributes': c.get('attributes', {}),
        })
    await db.flush()
    changed = await write_credits(db, credit_rows)
    retired=doc.get('retired_credit_keys') or []
    if retired:
        await db.execute(update(CatalogueCredit).where(CatalogueCredit.work_id==work.id,
            CatalogueCredit.provider==provider,CatalogueCredit.source_key.in_(retired))
            .values(attributes=CatalogueCredit.attributes.op('||')({'source_active':False}))
            .execution_options(synchronize_session=False))
    # A complete authoritative screen-credit response replaces obsolete rows.
    # Partial payloads and other providers retain their last successful credits.
    if provider == "tmdb" and work.kind in ("movie", "series") and doc.get("coverage", {}).get("credits_complete"):
        keys = {str(c["source_key"])[:200] for c in doc["credits"] if not c.get("edition_identity")}
        removed = await db.execute(delete(CatalogueCredit).where(CatalogueCredit.work_id == work.id,
            CatalogueCredit.provider == provider, CatalogueCredit.source_key.not_in(keys)))
        changed |= bool(removed.rowcount)
    if work.kind in ("movie", "series") and project_screen_roles:
        missing = changed or await db.scalar(select(CatalogueCredit.id).where(CatalogueCredit.work_id == work.id,
            CatalogueCredit.role == 'actor', CatalogueCredit.character_label.is_not(None),
            CatalogueCredit.screen_character_id.is_(None)).limit(1))
        if missing:
            from core.screen_characters import project_characters
            await project_characters(db, work.id)
    appearances={}
    for c in doc["characters"]:
        character = await upsert_entity(db, c["character"], provider)
        if character.kind != "character":
            raise IdentityConflict("Appearance requires a fictional character")
        appearance=await upsert(
            db,
            CharacterAppearance,
            {
                "work_id": work.id,
                "character_id": character.id,
                "provider": provider,
                "attributes": c.get("attributes", {}),
            },
            ["work_id", "character_id", "provider"],
            preserve_missing=True,
        )
        for item in c['character']['identities']:
            appearances[(item['namespace'],str(item['external_id']))]=appearance.id
    performances=doc.get('performances') or []
    complete_keys=set(doc.get('performance_keys_complete') or [])
    if performances or complete_keys:
        keys=complete_keys|{p['credit_key'] for p in performances}
        credits={row.source_key:row for row in await db.scalars(select(CatalogueCredit).where(
            CatalogueCredit.work_id==work.id,CatalogueCredit.provider==provider,
            CatalogueCredit.source_key.in_(keys)))}
        incoming={str(credit['source_key'])[:200]:credit for credit in doc['credits']}
        if not complete_keys<=set(credits) or not complete_keys<=set(incoming):
            raise IdentityConflict('Complete performance evidence requires a credit from this work and source')
        rows=[]
        for performance in performances:
            credit=credits.get(performance['credit_key'])
            character=performance['character_identity']
            appearance_id=appearances.get((character['namespace'],str(character['external_id'])))
            language=performance.get('language','')
            if not credit or credit.role not in ('actor','voice_actor','narrator') or not appearance_id or not isinstance(language,str) or len(language)>80:
                raise IdentityConflict('Performance requires a performer and character from this work and source')
            rows.append({'work_id':work.id,'credit_id':credit.id,'appearance_id':appearance_id,'language':language,'source':provider})
        # Repeated source statements are idempotent. Composite database FKs and
        # the existing performer trigger independently enforce the work boundary.
        unique={(row['credit_id'],row['appearance_id'],row['language']):row for row in rows}
        if complete_keys:
            obsolete=delete(CharacterPerformance).where(CharacterPerformance.work_id==work.id,
                CharacterPerformance.source==provider,CharacterPerformance.credit_id.in_([credits[key].id for key in complete_keys]))
            if unique:obsolete=obsolete.where(tuple_(CharacterPerformance.credit_id,CharacterPerformance.appearance_id,
                CharacterPerformance.language).not_in(list(unique)))
            await db.execute(obsolete.execution_options(synchronize_session=False))
            for key in complete_keys:
                # These fields describe a fully retrieved source statement;
                # removing its qualifier must not retain an obsolete label.
                credits[key].character_label=incoming[key].get('character_label')
                credits[key].position=incoming[key].get('position')
        rows=list(unique.values())
        for offset in range(0,len(rows),200):
            await db.execute(insert(CharacterPerformance).values(rows[offset:offset+200])
                .on_conflict_do_nothing(index_elements=['credit_id','appearance_id','language']))
    for e in doc["editions"]:
        if work.kind != "book":
            raise IdentityConflict("Edition requires a book work")
        edition = await upsert_entity(db, e["entity"], provider)
        publisher = (
            await upsert_entity(db, e["publisher"], provider)
            if e.get("publisher")
            else None
        )
        old = await db.get(BookEdition, edition.id)
        if old and old.work_id != work.id:
            raise IdentityConflict("Edition already belongs to another book work")
        values = {
            "entity_id": edition.id,
            "work_id": work.id,
            "publisher_id": publisher.id if publisher else None,
            **{k: e.get(k) for k in ("release_date", "language", "format", "pages")},
        }
        # Partial editions may not clear previously known descriptive fields.
        if old:
            values = {k: v for k, v in values.items() if has_value(v)}
            if provider == "openlibrary":
                values = {
                    k: v
                    for k, v in values.items()
                    if k in ("entity_id", "work_id") or not has_value(getattr(old, k))
                }
        await upsert(db, BookEdition, values, ["entity_id"])
    for c in doc["credits"]:
        if not c.get("edition_identity"):
            continue
        x = c["edition_identity"]
        mapping = await resolve_identity(db, x["namespace"], x["external_id"])
        edition = await db.get(BookEdition, mapping.entity_id) if mapping else None
        if not edition or edition.work_id != work.id:
            raise IdentityConflict(
                "Edition credit requires an edition of the same work"
            )
        person = await upsert_entity(db, c["contributor"], provider)
        await upsert(
            db,
            CatalogueCredit,
            {
                "work_id": work.id,
                "edition_id": edition.entity_id,
                "contributor_id": person.id,
                "provider": provider,
                "source_key": str(c["source_key"]),
                "role": c["role"],
                "role_label": c.get("role_label"),
                "scope": "edition",
            },
            ["work_id", "provider", "source_key"],
            preserve_missing=True,
        )
    current_releases = set()
    for r in doc["releases"]:
        if work.kind != "game":
            raise IdentityConflict("Release requires a game work")
        release = await upsert_entity(db, r["entity"], provider)
        if r.get('platform_namespace') == 'igdb.platform':
            current_releases.add(release.id)
        old = await db.get(GameRelease, release.id)
        if old and old.work_id != work.id:
            raise IdentityConflict("Release already belongs to another game work")
        values = {
            "entity_id": release.id,
            "work_id": work.id,
            **{
                k: r.get(k)
                for k in (
                    "platform_namespace",
                    "platform_id",
                    "platform_name",
                    "region",
                    "release_date",
                )
            },
        }
        if old:
            values = {k: v for k, v in values.items() if has_value(v)}
        if provider=='igdb' and (release.attributes or {}).get('release_date_projection') in (1,2,3):
            values['release_date']=(release.attributes or {}).get('release_date')
        await upsert(db, GameRelease, values, ["entity_id"])
    if provider == 'igdb' and work.kind == 'game' and doc.get('coverage', {}).get('release_dates') == 'provider_projection':
        # A provider may replace release IDs when postponing a game. Retaining
        # superseded rows makes the earliest-per-platform view show old dates.
        await db.execute(delete(GameRelease).where(GameRelease.work_id == work.id,
            GameRelease.platform_namespace == 'igdb.platform', GameRelease.entity_id.not_in(current_releases)))
    child_edges={'dlc':set(),'expansion':set()}
    for r in doc["relationships"]:
        target = await upsert_entity(db, r["target"], provider)
        source_id, target_id = (
            (target.id, work.id) if r.get("reverse") else (work.id, target.id)
        )
        if source_id == target_id:
            continue
        if target_id==work.id and r['relation'] in child_edges:
            child_edges[r['relation']].add(source_id)
        await upsert(
            db,
            CatalogueRelationship,
            {
                "source_id": source_id,
                "target_id": target_id,
                "relation": r["relation"],
                "provider": provider,
                "attributes": {**r.get("attributes", {}),**({'source_active':True}
                    if provider=='igdb' and r['relation'] in child_edges else {})},
            },
            ["source_id", "target_id", "relation", "provider"],
            preserve_missing=True,
        )
    if provider=='igdb' and work.kind=='game' and doc.get('coverage',{}).get('children_complete') is True:
        # Only a successful complete child projection can withdraw old IGDB
        # relationships. Personal child records and other sources are retained.
        for relation,ids in child_edges.items():
            await db.execute(update(CatalogueRelationship).where(CatalogueRelationship.provider=='igdb',
                CatalogueRelationship.target_id==work.id,CatalogueRelationship.relation==relation,
                CatalogueRelationship.source_id.not_in(ids)).values(
                    attributes=CatalogueRelationship.attributes.op('||')({'source_active':False})))
    await db.flush()
    if work.kind == "book":
        await rollup_book_countries(db, work)
    return work


async def rollup_book_countries(db, work):
    """Work-level countries cover ingested editions; editions keep their own."""
    from core.countries import country_codes
    attrs = await db.scalars(select(CatalogueEntity.attributes).join(
        BookEdition, BookEdition.entity_id == CatalogueEntity.id,
    ).where(BookEdition.work_id == work.id))
    countries = sorted({code for data in attrs for code in country_codes(data.get("publication_countries"))})
    if countries:
        merge_fields(work, {"attributes": {"countries": countries, "publication_countries": countries,
                                          "country_basis": "publication"}}, "openlibrary")


async def link_performance(db, credit_id, appearance_id, language=""):
    credit = await db.get(CatalogueCredit, credit_id)
    appearance = await db.get(CharacterAppearance, appearance_id)
    if not credit or not appearance or credit.work_id != appearance.work_id:
        raise IdentityConflict("Performance must belong to the same work")
    person = await db.get(CatalogueEntity, credit.contributor_id)
    if person.kind != "person" or credit.role not in (
        "actor",
        "voice_actor",
        "narrator",
    ):
        raise IdentityConflict("Performance requires a performer credit")
    return await upsert(
        db,
        CharacterPerformance,
        {
            "work_id": credit.work_id,
            "credit_id": credit.id,
            "appearance_id": appearance.id,
            "language": language,
            'source':'reviewed',
        },
        ["credit_id", "appearance_id", "language"],
    )


async def unlink_performance(db, performance_id):
    await write_lock(db)
    row = await db.get(CharacterPerformance, performance_id)
    if not row:
        return False
    await db.delete(row)
    return True


def refresh_result(row, status):
    return {
        "entity_id": row.entity_id,
        "status": status,
        "fetched_at": row.fetched_at,
        "error_code": row.error_code,
        "next_attempt_at": row.next_attempt_at,
        "coverage": public_coverage(row.coverage),
    }


def background_status(row, state, now=None):
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    retry = row.next_attempt_at or row.lease_until
    seconds = max(0, int((retry - now).total_seconds()) + 1) if retry else 0
    if row.lease_token:
        seconds = min(5, seconds)
    return {'state': state, 'error': row.error_code, 'retry_after': seconds,
            'pending': (row.coverage or {}).get('pending', False), 'images': (row.coverage or {}).get('images', 0)}


def cached_refresh_status(row, now):
    if row.lease_until and row.lease_until > now:
        return "refreshing"
    if row.expires_at and row.expires_at > now:
        return "cached"
    if row.next_attempt_at and row.next_attempt_at > now:
        return "last_good" if row.fetched_at else "retry_pending"
    return None


_REFRESH_STATE_COLUMNS = ('entity_id', 'coverage', 'fetched_at', 'expires_at',
                          'attempts', 'error_code', 'next_attempt_at', 'lease_token', 'lease_until')


async def record_refresh_failure(db, row, token, error, base_delay):
    # Retry bookkeeping only changes this snapshot. Publication still takes
    # the catalogue lock before locking the snapshot or changing identities.
    try:
        await db.refresh(row, attribute_names=_REFRESH_STATE_COLUMNS, with_for_update=True)
        if row.lease_token != token:
            return "refreshing", False
        code = (
            error.code
            if isinstance(error, ProviderError)
            else "identity_conflict"
            if isinstance(error, IdentityConflict)
            else "timeout"
            if isinstance(error, asyncio.TimeoutError)
            else "ingestion_failed"
        )
        work=await release_context(db,row.entity_id) if code in CONTENT_FAILURES else None
        schedule_failure(row,code,datetime.now(timezone.utc).replace(tzinfo=None),work=work,
                         retry_after=getattr(error,'retry_after',None),base_delay=base_delay*2,max_delay=86400)
        return ("last_good" if row.fetched_at else "failed"), True
    except Exception:
        await db.rollback()
        raise ProviderError("ingestion_failed") from None


async def reusable_igdb_artwork(db, row, external_id, now):
    """Keep the original IGDB artwork observation during metadata-only refreshes."""
    if not row.fetched_at or (row.coverage or {}).get('artwork_policy_version') != GAME_ARTWORK_VERSION:
        return None, None
    fetched = cache_time(row.coverage.get('artwork_fetched_at')) or row.fetched_at
    work = await release_context(db, row.entity_id)
    if artwork_expiry(work.attributes if work else {}, fetched) <= now:
        return None, None
    game = MetadataSnapshot.payload['game']
    raw = (await db.execute(select(*(game[key].label(key) for key in IGDB_ARTWORK_FIELDS))
        .where(MetadataSnapshot.id == row.id, game['id'].astext == external_id))).mappings().one_or_none()
    # A version ID may resolve to a different root. Fetch the complete
    # parent projection in that case.
    return (fetched, {key: value for key, value in raw.items() if value is not None}) if raw is not None else (None, None)


async def refresh_metadata(
    db, providers, provider, kind, external_id, edition_page=None, *, additive=False, expected_entity_id=None,
    credit_groups=None, on_primary=None, primary_only=False, publish_in_transaction=None,
):
    providers.validate(provider, kind)
    namespace = f"{provider}.{kind}"
    if provider == "openlibrary" and str(external_id).endswith("M"):
        namespace = "openlibrary.edition"
    external_id = validate_identity(
        namespace,
        external_id,
        "edition" if namespace == "openlibrary.edition" else kind,
    )
    from core.local_authority import is_local
    if is_local(provider):
        identity = await resolve_identity(db, namespace, external_id)
        entity_id = identity.entity_id if identity else None
        if expected_entity_id and entity_id and entity_id != expected_entity_id:
            return {"status": "conflict", "entity_id": None, "error": "identity_conflict", "retry_after": 0}
        return {"status": "local" if entity_id else "unavailable", "entity_id": entity_id,
                "error": None if entity_id else "local_missing", "retry_after": 0}
    if edition_page is not None and (
        provider not in ("hardcover", "openlibrary")
        or kind != "book"
        or not 1 <= edition_page <= 10000
    ):
        raise ProviderError("invalid_request")
    snapshot_kind = "edition_page" if edition_page else kind
    snapshot_id = f"{external_id}:{edition_page}" if edition_page else external_id
    token = uuid.uuid4().hex
    # The unique provider key and the row lock below serialize competing
    # claims. Commit before entering provider admission or publishing identities.
    await db.execute(
        insert(MetadataSnapshot)
        .values(provider=provider, kind=snapshot_kind, external_id=snapshot_id,
                coverage=requested_coverage(datetime.now(timezone.utc).replace(tzinfo=None)))
        .on_conflict_do_nothing()
    )
    row = (
        await db.execute(
            select(MetadataSnapshot)
            .where(
                MetadataSnapshot.provider == provider,
                MetadataSnapshot.kind == snapshot_kind,
                MetadataSnapshot.external_id == snapshot_id,
            )
            .options(defer(MetadataSnapshot.payload))
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    ).scalar_one()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cached_status = cached_refresh_status(row, now)
    if cached_status:
        result = refresh_result(row, cached_status)
        await db.commit()
        return result
    row.lease_token = token
    row.lease_until = now + timedelta(minutes=3)
    snapshot_row_id=row.id
    artwork_fetched, saved_artwork = (await reusable_igdb_artwork(db, row, external_id, now)
                                      if provider == 'igdb' else (None, None))
    await db.commit()
    async def verify_game(doc):
        if provider!='igdb':return
        if not any(x['namespace']==namespace and x['external_id']==external_id for x in doc['work']['identities']):
            raise IdentityConflict('Provider reply identity mismatch')
        if expected_entity_id:
            identity=await resolve_identity(db,namespace,external_id)
            if not identity or identity.entity_id!=expected_entity_id:raise IdentityConflict('Game identity changed during retrieval')

    async def primary(doc,payload):
        # Commit the next interaction before fetching optional characters.
        # Established content remains intact until its full refresh succeeds.
        await write_lock(db)
        await db.refresh(row, attribute_names=_REFRESH_STATE_COLUMNS, with_for_update=True)
        if row.lease_token!=token:raise IdentityConflict('Metadata lease changed')
        await verify_game(doc)
        if not row.fetched_at:
            async with db.begin_nested():
                entity=await ingest_document(db,doc,provider)
                if expected_entity_id and entity.id!=expected_entity_id:raise IdentityConflict('Existing title bridge requires review')
                row.entity_id=entity.id;row.payload=payload;row.coverage=retain_demand(row,{**doc.get('coverage',{}),'primary_complete':True})
                row.fetched_at=datetime.now(timezone.utc).replace(tzinfo=None);row.expires_at=None
                row.error_code=None
        await db.commit()
        await on_primary(row.entity_id)
    try:
        if edition_page and provider == "openlibrary":
            doc, payload = await providers.openlibrary_editions_page(
                external_id, edition_page
            )
        elif edition_page:
            doc, payload = await providers.book_editions_page(
                int(external_id), edition_page
            )
        else:
            options = {'credit_groups': credit_groups} if credit_groups is not None else {}
            if on_primary and provider=='igdb':options['on_primary']=primary
            if primary_only:options['primary_only']=True
            if saved_artwork is not None:options['include_artwork']=False
            doc, payload = await providers.detail(provider, kind, external_id, **options)
        # Recheck ownership before publishing. Late workers cannot overwrite.
        await write_lock(db)
        await db.refresh(row, attribute_names=_REFRESH_STATE_COLUMNS, with_for_update=True)
        if row.lease_token != token:
            result = refresh_result(row, "refreshing")
            await db.commit()
            return result
        async with db.begin_nested():
            await verify_game(doc)
            if additive:
                if not any(x['namespace'] == namespace and x['external_id'] == external_id
                           for x in doc['work']['identities']):
                    raise IdentityConflict('Provider reply identity mismatch')
                from core.catalogue_additive import fill_document
                entity = await fill_document(db, doc, provider, credit_groups=credit_groups)
            else:
                entity = await ingest_document(db, doc, provider)
            if expected_entity_id and entity.id != expected_entity_id:
                raise IdentityConflict('Existing title bridge requires review')
            row.entity_id = entity.id
            if saved_artwork is not None and str((payload.get('game') or {}).get('id')) == external_id:
                payload['game'] = {**saved_artwork, **payload['game']}
            else:
                artwork_fetched = None
            row.payload = payload
            row.coverage = retain_demand(row,doc.get("coverage", {}))
            row.fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
            row.expires_at = row.fetched_at + timedelta(
                days=30 if provider == "hardcover" else 7
            )
            if provider == 'igdb':
                artwork_fetched = artwork_fetched or row.fetched_at
                row.coverage = {**row.coverage, 'artwork_fetched_at': artwork_fetched.isoformat()}
                row.expires_at = min(row.expires_at, artwork_expiry(entity.attributes or {}, artwork_fetched))
            row.attempts = 0
            row.error_code = None
            row.next_attempt_at = None
            if provider == 'igdb' and kind == 'game':
                from core.game_metadata import publish_primary_observation
                publish_primary_observation(entity, row)
            if publish_in_transaction is not None:
                # Database-only projection: this callback shares the publication
                # transaction and short identity lock, before the final commit.
                await publish_in_transaction(entity, row)
        status = "updated"
    except asyncio.CancelledError:
        await db.rollback()
        owned=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.id==snapshot_row_id)
            .options(defer(MetadataSnapshot.payload)).with_for_update())
        if owned and owned.lease_token==token:
            owned.lease_token=owned.lease_until=None;owned.next_attempt_at=datetime.now(timezone.utc).replace(tzinfo=None)
        await db.commit()
        raise
    except (ProviderError, IdentityConflict, asyncio.TimeoutError) as e:
        status, owned = await record_refresh_failure(db, row, token, e, 60)
        if not owned:
            result = refresh_result(row, status)
            await db.commit()
            return result
    except Exception as e:
        # Reset a failed transaction, then retain a durable, redacted retry state.
        await db.rollback()
        status, owned = await record_refresh_failure(db, row, token, e, 60)
        if not owned:
            result = refresh_result(row, status)
            await db.commit()
            return result
    row.lease_token = None
    row.lease_until = None
    result = refresh_result(row, status)
    await db.commit()
    return result


async def refresh_prices(db, providers, work_id, appid, country):
    from core.countries import country_code
    country=country_code(country) if isinstance(country,str) else None
    if not country:raise ProviderError('invalid_request')
    appid = validate_identity("steam.app", appid, "game")
    mapping = await resolve_identity(db, "steam.app", appid)
    work = await db.get(CatalogueEntity, work_id)
    if not mapping or mapping.entity_id != work_id or not work or work.kind != "game":
        raise IdentityConflict("Prices require a verified Steam AppID for this game")
    # The same durable lease/cache machinery bounds price refreshes across users.
    key = f"{appid}:{country}"
    await write_lock(db)
    await db.execute(
        insert(MetadataSnapshot)
        .values(provider="itad", kind="price", external_id=key,
                coverage=requested_coverage(datetime.now(timezone.utc).replace(tzinfo=None)))
        .on_conflict_do_nothing()
    )
    state = (
        await db.execute(
            select(MetadataSnapshot)
            .where(
                MetadataSnapshot.provider == "itad",
                MetadataSnapshot.kind == "price",
                MetadataSnapshot.external_id == key,
            )
            .with_for_update()
        )
    ).scalar_one()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cached_status = cached_refresh_status(state, now)
    if cached_status:
        result = refresh_result(state, cached_status)
        await db.commit()
        return result
    if pause_unused(state,now):
        result=refresh_result(state,'last_good' if state.fetched_at else 'failed')
        await db.commit();return result
    token = uuid.uuid4().hex
    state.lease_token = token
    state.lease_until = now + timedelta(minutes=3)
    await db.commit()
    try:
        prices = await providers.steam_prices(appid, country)
        await write_lock(db)
        await db.refresh(state, with_for_update=True)
        if state.lease_token != token:
            result = refresh_result(state, "refreshing")
            await db.commit()
            return result
        async with db.begin_nested():
            await write_lock(db)
            mapping=await resolve_identity(db,'steam.app',appid)
            if not mapping or mapping.entity_id!=work_id:
                raise IdentityConflict('Steam identity changed during offer refresh')
            await bind_identity(
                db,
                work_id,
                "itad.game",
                prices["itad_id"],
                "itad",
                {"steam_app_id": appid},
            )
            # A successful no-offer result clears current price, but a missing
            # historical low never erases the previous verified low/date.
            values = {
                k: prices[k]
                for k in (
                    "current",
                    "historical_low",
                    "historical_low_at",
                    "url",
                    "payload",
                )
            }
            if not values["historical_low"] or not values["historical_low_at"]:
                values.pop("historical_low")
                values.pop("historical_low_at")
            stamp = datetime.now(timezone.utc).replace(tzinfo=None)
            refresh_after = stamp + timedelta(hours=6)
            from core.itad_prices import offer_expiry
            expiry = offer_expiry((prices['current'] or {}).get('expires_at'))
            if expiry:
                # Give the provider a short propagation window before retrying an ended price.
                refresh_after = min(refresh_after, max(stamp, expiry.replace(tzinfo=None)) + timedelta(minutes=5))
            await upsert(
                db,
                SteamPriceSnapshot,
                {
                    "work_id": work_id,
                    "steam_app_id": appid,
                    "country": country,
                    "fetched_at": stamp,
                    "refresh_after": refresh_after,
                    **values,
                },
                ["work_id", "steam_app_id", "country"],
            )
            state.entity_id = work_id
            state.payload = prices["payload"]
            state.coverage=retain_demand(state,{'state':'complete','complete':True,'steam_app_id':appid,'country':country})
            state.fetched_at = stamp
            state.expires_at = refresh_after
            state.error_code = None
            state.next_attempt_at = None
            state.attempts = 0
        status = "updated"
    except asyncio.CancelledError:
        await db.rollback()
        await write_lock(db)
        await db.refresh(state,with_for_update=True)
        if state.lease_token==token:
            state.lease_token=state.lease_until=None
            state.next_attempt_at=datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(seconds=5)
            await db.commit()
        raise
    except (ProviderError, IdentityConflict, asyncio.TimeoutError) as e:
        status, owned = await record_refresh_failure(db, state, token, e, 120)
        if not owned:
            result = refresh_result(state, status)
            await db.commit()
            return result
    except Exception as e:
        await db.rollback()
        status, owned = await record_refresh_failure(db, state, token, e, 120)
        if not owned:
            result = refresh_result(state, status)
            await db.commit()
            return result
    state.lease_token = None
    state.lease_until = None
    result = refresh_result(state, status)
    await db.commit()
    return result


async def backfill_legacy(db, media_cursor=0, show_cursor=0, limit=50):
    from models.media import Media
    from models.show import Show
    from models.title_credits import TitleCredits
    from models.base import MediaType

    result = {
        "media_cursor": media_cursor,
        "show_cursor": show_cursor,
        "imported": 0,
        "conflicts": [],
    }
    rows = (
        (
            await db.execute(
                select(Media)
                .where(
                    Media.id > media_cursor,
                    Media.media_type.in_(
                        [MediaType.movie, MediaType.series, MediaType.person]
                    ),
                )
                .order_by(Media.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )

    async def one(row, show=False):
        kind = "series" if show else row.media_type.value
        ids = []
        if row.tmdb_id:
            ids.append(identity(f"tmdb.{kind}", row.tmdb_id))
        if getattr(row, "tvdb_id", None) and kind == "series":
            ids.append(identity("tvdb.series", row.tvdb_id))
        if getattr(row, "imdb_id", None) and kind != "person":
            ids.append(identity("imdb.title", row.imdb_id))
        if not ids:
            return
        values = {
            "kind": kind,
            "name": row.title,
            "description": getattr(row, "overview", None),
            "image_url": image(getattr(row, "poster_path", None)),
            "identities": ids,
            "attributes": {
                "release_date": getattr(row, "release_date", None)
                or getattr(row, "first_air_date", None),
                "runtime": getattr(row, "runtime", None),
            },
        }
        try:
            async with db.begin_nested():
                doc = document(values)
                # Reduced compatibility snapshots still have verified person IDs.
                if row.tmdb_id and kind in ("movie", "series"):
                    cache = (
                        await db.execute(
                            select(TitleCredits).where(
                                TitleCredits.tmdb_id == row.tmdb_id,
                                TitleCredits.media_type == kind,
                            )
                        )
                    ).scalar_one_or_none()
                    if cache:
                        for field, role, namespace in [
                            ("cast", "actor", "tmdb.person"),
                            ("directors", "director", "tmdb.person"),
                            ("writers", "writer", "tmdb.person"),
                            ("studios", "producer", "tmdb.company"),
                            ("networks", "broadcaster", "tmdb.network"),
                        ]:
                            for p in getattr(cache, field) or []:
                                if p.get("id"):
                                    doc["credits"].append(
                                        {
                                            "contributor": {
                                                "kind": "person"
                                                if namespace == "tmdb.person"
                                                else "organization",
                                                "name": p.get("name")
                                                or f"{namespace}:{p['id']}",
                                                "identities": [
                                                    identity(namespace, p["id"])
                                                ],
                                            },
                                            "role": role,
                                            "source_key": f"{field}:{p['id']}",
                                        }
                                    )
                entity = await ingest_document(db, doc, "legacy")
                await upsert(
                    db,
                    CatalogueShowLink if show else CatalogueLegacyLink,
                    {"show_id" if show else "media_id": row.id, "entity_id": entity.id},
                    ["show_id" if show else "media_id"],
                )
                result["imported"] += 1
        except IdentityConflict:
            result["conflicts"].append(
                {"table": "shows" if show else "media", "id": row.id}
            )

    for row in rows:
        await one(row)
        result["media_cursor"] = row.id
    shows = (
        (
            await db.execute(
                select(Show).where(Show.id > show_cursor).order_by(Show.id).limit(limit)
            )
        )
        .scalars()
        .all()
    )
    for row in shows:
        await one(row, True)
        result["show_cursor"] = row.id
    result["has_more"] = len(rows) == limit or len(shows) == limit
    await db.commit()
    return result

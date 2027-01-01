"""Prepare viewer-neutral game presentation from the local catalogue."""

import asyncio
import logging

from datetime import timedelta
from functools import lru_cache
from typing import NamedTuple

from sqlalchemy import DateTime, Integer, String, and_, bindparam, case, column, false, func, literal, select, text, true
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from core.game_children import has_children
from core.game_source_cache import session_factory, utcnow
from core.media_details import game_releases, primary_details, work_details
from core.media_related import relationship_edges
from core.read_models import (Document, DocumentKey, Source, current_document, is_current, observe_sources,
                              publish, read_document, stale_or_current_document, swr_variants_lateral)
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueRelationship

logger = logging.getLogger(__name__)
_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_LIMIT = 2
_pending = set()


class ProviderIdentity(NamedTuple):
    namespace: str
    external_id: str
    source: str | None = None
    evidence: dict | None = None


class OverviewInputs(NamedTuple):
    work: CatalogueEntity | None = None
    identities: list[ProviderIdentity] | None = None
    document: Document | None = None
    viewer_state: object = None
    quote: object = None
    friends: list[dict] | None = None
    related: dict | None = None
    show_anime: bool | None = None
    editions: dict | None = None
    imdb_dataset: str | None = None
    job_headers: dict | None = None
    has_shared_credit: bool = False
    related_stale: bool = False


def _job_headers_columns(doc_ready):
    from core.game_imdb_enrichment import active_principals
    from core.game_imdb_snapshot import FALLBACK_ERRORS
    from models.catalogue import MetadataSnapshot

    ms = MetadataSnapshot
    usable_principals = case((
        (ms.provider == 'imdb') & (ms.kind == 'game_credit_job')
        & ms.error_code.in_(FALLBACK_ERRORS)
        & ms.coverage['principal_generation'].astext.is_not(None),
        active_principals(CatalogueEntity.id).correlate(CatalogueEntity),
    ), else_=False)
    headers_sub = select(func.jsonb_object_agg(
        func.concat(ms.provider, ':', ms.kind),
        func.jsonb_build_object(
            'coverage', ms.coverage['state'].astext,
            'complete', ms.coverage['complete'].as_boolean(),
            'received', ms.coverage['received'].as_integer(),
            'total', ms.coverage['total'].as_integer(),
            'requested_at', ms.coverage['requested_at'].astext,
            'access_revision', ms.coverage['access_revision'].as_integer(),
            'usable_principals', usable_principals,
            'lease_until', ms.lease_until,
            'next_attempt_at', ms.next_attempt_at,
            'error_code', ms.error_code,
            'expires_at', ms.expires_at,
        ),
    )).where(
        ms.external_id == func.cast(CatalogueEntity.id, String),
        ((ms.provider == 'imdb') & (ms.kind == 'game_credit_job'))
        | ((ms.provider == 'steam') & ms.kind.in_(('game_achievement_job', 'game_ratings_job', 'game_info_job'))),
    ).correlate(CatalogueEntity).scalar_subquery()
    shared_credit = select(literal(1)).where(
        ms.provider == 'imdb', ms.kind == 'game_credit_shared', ms.entity_id == CatalogueEntity.id,
    ).correlate(CatalogueEntity).exists()
    return (
        case((doc_ready, headers_sub)).label('overview_job_headers'),
        case((doc_ready, shared_credit), else_=False).label('overview_has_shared_credit'),
    )


def with_overview_quote(query, document, region, *, correlate=()):
    from core.game_offers import selected_quote

    steam = aliased(CatalogueIdentity)
    # Match the direct Steam selection. Editions borrowing a store owner
    # validate against the resolved owner and use the standard read instead.
    preferred = CatalogueEntity.attributes['steam_primary_app_id'].astext
    app = func.coalesce(func.max(steam.external_id).filter(steam.external_id == preferred),
                        case((func.count() == 1, func.min(steam.external_id))))
    direct = select(app.label('app')).where(steam.entity_id == CatalogueEntity.id, steam.namespace == 'steam.app',
        steam.external_id.op('~')(r'^[1-9][0-9]{0,18}$'), document.c.revision.is_not(None)
    ).correlate(CatalogueEntity, document).lateral('overview_app')
    quote = selected_quote(CatalogueEntity.id, direct.c.app, region).correlate(
        CatalogueEntity, direct, *correlate).lateral('overview_quote')
    return query.add_columns(direct.c.app, *quote.c).outerjoin(direct, true()).outerjoin(quote, true())


def with_overview_editions(query, document, *, clock=None, local_igdb: bool | None = None):
    from core.game_editions import local_edition_cards, observed_edition_rows
    from core.local_authority import is_local

    root = aliased(CatalogueIdentity)
    preferred = func.nullif(CatalogueEntity.attributes['igdb_id'].astext, '')
    native = func.coalesce(func.max(root.external_id).filter(root.external_id == preferred),
                           case((and_(preferred.is_(None), func.count() == 1), func.min(root.external_id))))
    binding = select(native.label('native')).where(root.entity_id == CatalogueEntity.id, root.namespace == 'igdb.game',
        document.c.revision.is_not(None)).correlate(CatalogueEntity, document).lateral('overview_native')
    empty = literal([], type_=JSONB)
    use_local = is_local('igdb') if local_igdb is None else local_igdb
    if use_local:
        cards = local_edition_cards(binding.c.native, binding)
        ready = and_(document.c.revision.is_not(None), binding.c.native.is_not(None))
        return query.add_columns(
            binding.c.native.label('overview_native'),
            case((ready, func.coalesce(cards, empty))).label('overview_editions'),
        ).outerjoin(binding, true())
    stamp = literal(clock, type_=DateTime()) if clock is not None else bindparam('overview_edition_clock', type_=DateTime())
    observed = observed_edition_rows(binding.c.native, stamp).correlate(binding).lateral('overview_edition_rows')
    observed_array = func.jsonb_typeof(observed.c.rows) == 'array'
    saved = func.jsonb_array_elements(case((observed_array, observed.c.rows), else_=empty)).table_valued(
        column('value', JSONB), with_ordinality='position').render_derived()
    target = aliased(CatalogueEntity)
    identity = aliased(CatalogueIdentity)
    card = func.jsonb_build_object('id', target.id, 'title', target.name, 'poster', target.image_url,
                                  'year', saved.c.value['year'].as_integer())
    cards = select(func.jsonb_agg(aggregate_order_by(card, saved.c.position))).select_from(saved).join(
        identity, and_(identity.namespace == 'igdb.game', identity.external_id == saved.c.value['native'].astext)).join(
        target, target.id == identity.entity_id).where(target.id != CatalogueEntity.id).correlate(
        CatalogueEntity, observed).scalar_subquery()
    return query.add_columns(binding.c.native.label('overview_native'),
        case((observed_array, func.coalesce(cards, empty))).label('overview_editions')).outerjoin(
        binding, true()).outerjoin(observed, true())


def enabled():
    return True


def key(work_id):
    return DocumentKey('game_detail', str(work_id), 'original', 2)


@lru_cache(maxsize=32)
def overview_query(include_viewer, include_quote, include_related, local_igdb=False, meta_only=False):
    from core import game_activity, game_tracking
    from core.game_imdb_enrichment import CREDIT_OBSERVATION
    from core.game_imdb_bindings import DISPLAY_BINDING_FIELDS
    from models.game_mapping import GameMappingGeneration

    work_id = bindparam('overview_work_id', type_=Integer())
    viewer_id = bindparam('overview_viewer_id', type_=Integer())
    quote_region = bindparam('overview_quote_region', type_=String())
    title = CatalogueIdentity.namespace == 'imdb.title'
    proof = func.jsonb_build_object(*(item for field in DISPLAY_BINDING_FIELDS
                                     for item in (field, CatalogueIdentity.evidence[field])))
    bindings = select(func.jsonb_agg(func.jsonb_build_array(
        CatalogueIdentity.namespace, CatalogueIdentity.external_id,
        case((title, CatalogueIdentity.source)), case((title, proof))))).where(
        CatalogueIdentity.entity_id == CatalogueEntity.id).correlate(CatalogueEntity).scalar_subquery()
    key_ = key(0)
    document = swr_variants_lateral(key_.namespace, 'CAST(catalogue_entities.id AS text)', key_.schema_version, (key_.variant,))
    doc_payload_col = literal(None, type_=JSONB).label('payload') if meta_only else document.c.payload
    query = (select(CatalogueEntity, bindings, doc_payload_col, document.c.revision)
        .select_from(CatalogueEntity).outerjoin(document, CatalogueEntity.kind == 'game')
        .where(CatalogueEntity.id == work_id))
    if include_viewer:
        query = game_tracking.with_overview_state(query, viewer_id, document.c.revision.is_not(None))
        scores = game_activity.social_people_query(viewer_id, work_id, rated_following=True).subquery()
        summary = select(func.jsonb_agg(func.to_jsonb(scores.table_valued()))).scalar_subquery()
        query = query.add_columns(case((document.c.revision.is_not(None), summary)).label('overview_friends'))
    query = query.add_columns(document.c.stale.label('doc_stale'))
    if include_quote:
        query = with_overview_quote(query, document, quote_region)
    query = with_overview_editions(query, document, local_igdb=local_igdb)
    observed_dataset = CatalogueEntity.game_refresh_observations[CREDIT_OBSERVATION]['dataset_generation'].astext
    dataset = select(GameMappingGeneration.id).where(GameMappingGeneration.id == observed_dataset,
        GameMappingGeneration.source == 'imdb', GameMappingGeneration.active.is_(True),
        GameMappingGeneration.observed_at >= bindparam('overview_dataset_fresh_since', type_=DateTime())
    ).correlate(CatalogueEntity).scalar_subquery()
    query = query.add_columns(
        case((and_(document.c.revision.is_not(None), observed_dataset.is_not(None)), dataset)).label('overview_imdb_dataset'),
        *_job_headers_columns(document.c.revision.is_not(None)),
    )
    if include_related:
        from core import related_read_model
        from models import GlobalSettings

        related_key = related_read_model.document_key(True, 0)
        related = swr_variants_lateral(related_key.namespace, 'CAST(catalogue_entities.id AS text)',
                                       related_key.schema_version, (related_key.variant,))
        show_anime = select(GlobalSettings.show_anime).where(GlobalSettings.id == 1).scalar_subquery()
        rel_payload_col = literal(None, type_=JSONB).label('overview_related') if meta_only else related.c.payload.label('overview_related')
        query = query.add_columns(
            rel_payload_col,
            related.c.revision.label('overview_related_revision'),
            related.c.stale.label('overview_related_stale'),
            case((related.c.revision.is_not(None), show_anime)).label('overview_show_anime'),
        ).outerjoin(related, document.c.revision.is_not(None))
    return query


def attach_overview_read(query, work_id, viewer_id, country, *, include_related: bool, include_quote: bool | None = None,
                         local_igdb: bool | None = None, meta_only: bool = False):
    """Attach a warm game detail read onto an outer viewer-context query."""
    from core import game_activity, game_offers, game_tracking
    from core.game_imdb_enrichment import CREDIT_OBSERVATION
    from core.game_imdb_bindings import DISPLAY_BINDING_FIELDS
    from models import GlobalSettings, User, UserProfileData
    from models.game_mapping import GameMappingGeneration

    is_parameterized = not isinstance(work_id, int)
    if include_quote is None:
        detected_country = game_offers.country_code(country) if isinstance(country, str) else None
        include_quote = country is None or detected_country is not None
        fallback_region = literal(detected_country or 'US')
    else:
        fallback_region = country if is_parameterized else literal((game_offers.country_code(country) if isinstance(country, str) else None) or 'US')
    games_allowed = func.coalesce(User.is_admin, false()) | func.coalesce(User.games_access, false())
    saved_country = case((UserProfileData.country.op('~')(r'^\s*[A-Za-z]{2}\s*$'),
                          func.upper(func.btrim(UserProfileData.country))))
    region_expr = func.coalesce(saved_country, fallback_region)

    title = CatalogueIdentity.namespace == 'imdb.title'
    proof = func.jsonb_build_object(*(item for field in DISPLAY_BINDING_FIELDS
                                     for item in (field, CatalogueIdentity.evidence[field])))
    bindings = select(func.jsonb_agg(func.jsonb_build_array(
        CatalogueIdentity.namespace, CatalogueIdentity.external_id,
        case((title, CatalogueIdentity.source)), case((title, proof))))).where(
        CatalogueIdentity.entity_id == CatalogueEntity.id).correlate(CatalogueEntity).scalar_subquery()
    key_ = key(0)
    document = swr_variants_lateral(key_.namespace, 'CAST(catalogue_entities.id AS text)', key_.schema_version, (key_.variant,))
    doc_payload_col = literal(None, type_=JSONB).label('game_doc_payload') if meta_only else document.c.payload.label('game_doc_payload')
    query = (
        query.outerjoin(CatalogueEntity, and_(CatalogueEntity.id == work_id, games_allowed))
        .outerjoin(document, CatalogueEntity.kind == 'game')
        .add_columns(
            CatalogueEntity,
            case((CatalogueEntity.id.is_not(None), bindings)).label('game_bindings'),
            doc_payload_col,
            document.c.revision.label('game_doc_revision'),
            document.c.stale.label('game_doc_stale'),
        )
    )
    names = ['work', 'bindings', 'payload', 'revision', 'doc_stale']
    doc_ready = document.c.revision.is_not(None)
    query = game_tracking.with_overview_state(query, viewer_id, doc_ready, join_profile=False)
    names.extend(('entry', 'child', 'pin', 'artwork_id', 'favorite', 'exact_count'))
    scores = game_activity.social_people_query(viewer_id, work_id, rated_following=True).subquery()
    summary = select(func.jsonb_agg(func.to_jsonb(scores.table_valued()))).scalar_subquery()
    query = query.add_columns(case((doc_ready, summary)).label('overview_friends'))
    names.append('overview_friends')
    if include_quote:
        query = with_overview_quote(query, document, region_expr, correlate=(UserProfileData,))
        query = query.add_columns(region_expr.label('overview_quote_region_resolved'))
        names.extend(('app', *(col.key for col in game_offers.QUOTE_COLUMNS), 'quote_region'))
    if is_parameterized:
        query = with_overview_editions(query, document, local_igdb=local_igdb)
        fresh_since = bindparam('overview_dataset_fresh_since', type_=DateTime())
    else:
        clock = utcnow()
        query = with_overview_editions(query, document, clock=clock, local_igdb=local_igdb)
        fresh_since = literal(clock - timedelta(days=2), type_=DateTime())
    names.extend(('overview_native', 'overview_editions'))
    observed_dataset = CatalogueEntity.game_refresh_observations[CREDIT_OBSERVATION]['dataset_generation'].astext
    dataset = select(GameMappingGeneration.id).where(
        GameMappingGeneration.id == observed_dataset,
        GameMappingGeneration.source == 'imdb', GameMappingGeneration.active.is_(True),
        GameMappingGeneration.observed_at >= fresh_since,
    ).correlate(CatalogueEntity).scalar_subquery()
    query = query.add_columns(
        case((and_(doc_ready, observed_dataset.is_not(None)), dataset)).label('overview_imdb_dataset'),
        *_job_headers_columns(doc_ready),
    )
    names.extend(('overview_imdb_dataset', 'overview_job_headers', 'overview_has_shared_credit'))
    if include_related:
        from core import related_read_model

        related_key = related_read_model.document_key(True, 0)
        related = swr_variants_lateral(related_key.namespace, 'CAST(catalogue_entities.id AS text)',
                                       related_key.schema_version, (related_key.variant,))
        rel_payload_col = literal(None, type_=JSONB).label('overview_related') if meta_only else related.c.payload.label('overview_related')
        query = query.outerjoin(related, doc_ready).add_columns(
            rel_payload_col,
            related.c.revision.label('overview_related_revision'),
            related.c.stale.label('overview_related_stale'),
            case((related.c.revision.is_not(None), GlobalSettings.show_anime)).label('overview_show_anime'),
        )
        names.extend(('overview_related', 'overview_related_revision', 'overview_related_stale', 'overview_show_anime'))
    return query, names


async def unpack_attached_overview(
    db, values, names, viewer_id: int, *, include_related: bool,
    cached_doc: dict | None = None, cached_rel: dict | None = None, meta_only: bool = False,
) -> OverviewInputs:
    from core import game_activity, game_offers, game_tracking, read_model_ram, related_read_model
    from core.game_metadata import native_id

    mapping = dict(zip(names, values))
    work = mapping.get('work')
    if work is None:
        return OverviewInputs()
    identities = [ProviderIdentity(*identity) for identity in mapping.get('bindings') or ()]
    payload, revision = mapping.get('payload'), mapping.get('revision')
    doc_stale = bool(mapping.get('doc_stale'))
    related_payload = mapping.get('overview_related') if include_related else None
    related_rev = mapping.get('overview_related_revision') if include_related else None
    related_stale = bool(mapping.get('overview_related_stale')) if include_related else False

    doc_key = key(work.id)
    rel_key = related_read_model.document_key(True, work.id) if include_related else None
    if meta_only:
        if revision is not None:
            if cached_doc is not None and int(cached_doc['revision']) == int(revision):
                payload = cached_doc['payload']
            else:
                fresh = await read_document(db, doc_key, allow_stale=True)
                if fresh is not None:
                    payload, revision, doc_stale = fresh.payload, fresh.revision, fresh.stale
        if include_related and related_rev is not None:
            if cached_rel is not None and int(cached_rel['revision']) == int(related_rev):
                related_payload = cached_rel['payload']
            else:
                fresh_rel = await read_document(db, rel_key, allow_stale=True)
                if fresh_rel is not None:
                    related_payload, related_stale = fresh_rel.payload, fresh_rel.stale
    elif read_model_ram.enabled():
        if payload is not None and revision is not None:
            read_model_ram.put_document(
                db, doc_key.namespace, doc_key.identity, doc_key.variant, doc_key.schema_version,
                payload=payload, revision=int(revision), stale=doc_stale,
            )
        if include_related and related_payload is not None and related_rev is not None:
            read_model_ram.put_document(
                db, rel_key.namespace, rel_key.identity, rel_key.variant, rel_key.schema_version,
                payload=related_payload, revision=int(related_rev), stale=related_stale,
            )

    viewer_state = None
    friends = None
    if payload is not None and viewer_id is not None:
        viewer_state = game_tracking.present(
            work, mapping['entry'] or mapping['child'],
            pinned_banner=mapping['pin'], pinned_artwork_id=mapping['artwork_id'],
            favorite=mapping['favorite'], exact_count=mapping['exact_count'],
        )
        friends = game_activity.present_social_people(mapping.get('overview_friends') or (), viewer_id)
    quote = None
    quote_region = mapping.get('quote_region')
    if quote_region is not None and mapping.get('app') is not None:
        offer = {col.key: mapping[col.key] for col in game_offers.QUOTE_COLUMNS}
        quote = game_offers.OverviewQuote(mapping['app'], quote_region, offer if offer['steam_app_id'] is not None else None)
    editions = None
    if mapping.get('overview_editions') is not None and mapping.get('overview_native') == await native_id(db, work, identities):
        editions = {'editions': mapping['overview_editions'], 'status': {'state': 'ready'}}
    return OverviewInputs(
        work, identities, (Document(payload, revision, doc_stale) if payload is not None else None),
        viewer_state, quote, friends,
        related_payload if include_related else None,
        bool(mapping.get('overview_show_anime')) if include_related else None,
        editions, mapping.get('overview_imdb_dataset'),
        mapping.get('overview_job_headers') if payload is not None else None,
        bool(mapping.get('overview_has_shared_credit')) if payload is not None else False,
        related_stale if include_related else False,
    )


async def read_inputs(db, work_id, viewer_id=None, quote_region=None, *, include_related=False):
    from core import game_activity, game_offers, game_tracking, ram_warmer, read_model_ram, related_read_model
    from core.game_metadata import native_id
    from core.local_authority import is_local

    local_igdb = is_local('igdb')
    doc_key = key(work_id)
    rel_key = related_read_model.document_key(True, work_id) if include_related else None
    use_ram = read_model_ram.enabled()
    cached_doc = (
        read_model_ram.get_document_entry(db, doc_key.namespace, doc_key.identity, doc_key.variant, doc_key.schema_version)
        if use_ram else None
    )
    cached_rel = (
        read_model_ram.get_document_entry(db, rel_key.namespace, rel_key.identity, rel_key.variant, rel_key.schema_version)
        if (use_ram and rel_key is not None) else None
    )
    # Skip transferring large game_detail/game_related JSONB payloads when warm in RAM.
    meta_only = bool(cached_doc is not None and (not include_related or cached_rel is not None))
    if use_ram:
        ram_warmer.record_touch('read_model', f'{doc_key.namespace}:{doc_key.identity}:{doc_key.variant}:{doc_key.schema_version}')

    query = overview_query(viewer_id is not None, quote_region is not None, include_related, local_igdb, meta_only=meta_only)
    clock = utcnow()
    params = {'overview_work_id': work_id, 'overview_viewer_id': viewer_id,
        'overview_quote_region': quote_region,
        'overview_dataset_fresh_since': clock - timedelta(days=2)}
    if not local_igdb:
        params['overview_edition_clock'] = clock
    row = (await db.execute(query, params)).one_or_none()
    if row is None:
        return OverviewInputs()
    work, bindings, payload, revision = row[:4]
    doc_stale = bool(row.doc_stale)
    related_payload = row.overview_related if include_related else None
    related_rev = row.overview_related_revision if include_related else None
    related_stale = bool(row.overview_related_stale) if include_related else False

    if meta_only:
        if revision is not None:
            if cached_doc is not None and int(cached_doc['revision']) == int(revision):
                payload = cached_doc['payload']
            else:
                fresh = await read_document(db, doc_key, allow_stale=True)
                if fresh is not None:
                    payload, revision, doc_stale = fresh.payload, fresh.revision, fresh.stale
        if include_related and related_rev is not None:
            if cached_rel is not None and int(cached_rel['revision']) == int(related_rev):
                related_payload = cached_rel['payload']
            else:
                fresh_rel = await read_document(db, rel_key, allow_stale=True)
                if fresh_rel is not None:
                    related_payload, related_stale = fresh_rel.payload, fresh_rel.stale
    elif use_ram:
        if payload is not None and revision is not None:
            read_model_ram.put_document(
                db, doc_key.namespace, doc_key.identity, doc_key.variant, doc_key.schema_version,
                payload=payload, revision=revision, stale=doc_stale,
            )
        if include_related and related_payload is not None and related_rev is not None:
            read_model_ram.put_document(
                db, rel_key.namespace, rel_key.identity, rel_key.variant, rel_key.schema_version,
                payload=related_payload, revision=related_rev, stale=related_stale,
            )

    identities = [ProviderIdentity(*identity) for identity in bindings or ()]
    viewer_state = None
    friends = None
    if payload is not None and viewer_id is not None:
        entry, child, pin, artwork_id, favorite, exact_count = row[4:10]
        viewer_state = game_tracking.present(work, entry or child, pinned_banner=pin, pinned_artwork_id=artwork_id,
            favorite=favorite, exact_count=exact_count)
        friends = game_activity.present_social_people(row.overview_friends or (), viewer_id)
    quote = None
    if quote_region is not None and row.app is not None:
        offer = {column.key: row._mapping[column.key] for column in game_offers.QUOTE_COLUMNS}
        quote = game_offers.OverviewQuote(row.app, quote_region, offer if offer['steam_app_id'] is not None else None)
    editions = None
    if row.overview_editions is not None and row.overview_native == await native_id(db, work, identities):
        editions = {'editions': row.overview_editions, 'status': {'state': 'ready'}}
    return OverviewInputs(work, identities, (
        Document(payload, revision, doc_stale) if payload is not None else None), viewer_state, quote, friends,
        related_payload if include_related else None, bool(row.overview_show_anime) if include_related else None,
        editions, row.overview_imdb_dataset,
        row.overview_job_headers if payload is not None else None,
        bool(row.overview_has_shared_credit) if payload is not None else False,
        related_stale if include_related else False)


async def check_with_related_edges(db, work_id, document):
    # Metadata admission can commit. Recheck the document against the same
    # snapshot as the live relationship read, even when there are no edges.
    current = (stale_or_current_document(key(work_id)) if document.stale else current_document(key(work_id))).subquery()
    valid = select(select(current.c.revision == document.revision).scalar_subquery().label('valid')).subquery()
    edge = aliased(CatalogueRelationship, relationship_edges(work_id).subquery())
    rows = (await db.execute(select(edge, valid.c.valid).select_from(valid)
        .outerjoin(edge, true()).order_by(edge.id))).all()
    return bool(rows[0].valid), [row[0] for row in rows if row[0] is not None]


async def check_with_related_cards(db, work_id, document):
    from core import related_read_model

    current = (stale_or_current_document(key(work_id)) if document.stale else current_document(key(work_id))).subquery()
    valid = select(current.c.revision == document.revision).scalar_subquery()
    related = related_read_model.current(True, work_id).scalar_subquery()
    row = (await db.execute(select(valid, related))).one()
    return bool(row[0]), row[1]


def schedule(background, engine, work_id):
    from core.rebuild_coalescer import coalescer, debounce_seconds

    if debounce_seconds() > 0:
        coalescer.schedule('game_detail', (id(engine), work_id), lambda: _run_build(engine, work_id))
        return
    background.add_task(_run_build, engine, work_id)


async def _run_build(engine, work_id):
    pending = (engine, work_id)
    if pending in _pending or len(_pending) >= _LIMIT:
        return
    _pending.add(pending)
    try:
        async with asyncio.timeout(5):
            await build(engine, work_id)
    except (TimeoutError, SQLAlchemyError) as error:
        logger.warning('Game projection deferred for %s (%s)', work_id, type(error).__name__)
    finally:
        _pending.discard(pending)


async def build(engine, work_id):
    async with session_factory(engine).begin() as db:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        if not await db.scalar(_LOCK, {'namespace': 724164, 'id': work_id}):
            return False
        for slot in range(_LIMIT):
            if await db.scalar(_LOCK, {'namespace': 724165, 'id': slot}):
                break
        else:
            return False
        document_key = key(work_id)
        if await is_current(db, document_key):
            return True
        work = await db.get(CatalogueEntity, work_id)
        if not work or work.kind != 'game':
            return False
        sources = {Source('game_display', work_id), Source('game_detail_display', work_id), Source('game_detail_dlc', work_id)}
        details = await work_details(db, work, include_related=False, projection_sources=sources, include_game_characters=False)
        primary = primary_details(work, details['artwork'])
        primary.pop('background_status', None)
        payload = {'details': details, 'primary': primary, 'has_game_children': await has_children(db, work),
                   'releases': await game_releases(db, work, projection_sources=sources)}
        revisions = await observe_sources(db, sources)
        await db.execute(text("SET LOCAL lock_timeout = '100ms'"))
        return await publish(db, document_key, revisions, payload)

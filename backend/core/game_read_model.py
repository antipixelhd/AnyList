"""Prepare viewer-neutral game presentation from the local catalogue."""

import asyncio
import logging
import os
from typing import NamedTuple

from sqlalchemy import case, func, select, text, true
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from core.config import settings
from core.game_children import has_children
from core.game_source_cache import session_factory
from core.media_details import game_releases, primary_details, work_details
from core.media_related import relationship_edges
from core.read_models import Document, DocumentKey, Source, current_document, observe_sources, publish, read_document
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


def enabled():
    override = settings.game_detail_read_model
    return override if override is not None else os.getenv('PREVIEW_SLOT') == 'beta'


def key(work_id):
    return DocumentKey('game_detail', str(work_id), 'original', 2)


async def read_inputs(db, work_id):
    from core.game_imdb_bindings import DISPLAY_BINDING_FIELDS

    title = CatalogueIdentity.namespace == 'imdb.title'
    proof = func.jsonb_build_object(*(item for field in DISPLAY_BINDING_FIELDS
                                     for item in (field, CatalogueIdentity.evidence[field])))
    bindings = select(func.jsonb_agg(func.jsonb_build_array(
        CatalogueIdentity.namespace, CatalogueIdentity.external_id,
        case((title, CatalogueIdentity.source)), case((title, proof))))).where(
        CatalogueIdentity.entity_id == CatalogueEntity.id).correlate(CatalogueEntity).scalar_subquery()
    document = current_document(key(work_id)).subquery()
    row = (await db.execute(select(CatalogueEntity, bindings, document.c.payload, document.c.revision)
        .select_from(CatalogueEntity).outerjoin(document, CatalogueEntity.kind == 'game')
        .where(CatalogueEntity.id == work_id))).one_or_none()
    if row is None:
        return None, None, None
    work, identities, payload, revision = row
    return work, [ProviderIdentity(*identity) for identity in identities or ()], (
        Document(payload, revision, False) if payload is not None else None)


async def check_with_related_edges(db, work_id, document):
    # Metadata admission can commit. Recheck the document against the same
    # snapshot as the live relationship read, even when there are no edges.
    current = current_document(key(work_id)).subquery()
    valid = select(select(current.c.revision == document.revision).scalar_subquery().label('valid')).subquery()
    edge = aliased(CatalogueRelationship, relationship_edges(work_id).subquery())
    rows = (await db.execute(select(edge, valid.c.valid).select_from(valid)
        .outerjoin(edge, true()).order_by(edge.id))).all()
    return bool(rows[0].valid), [row[0] for row in rows if row[0] is not None]


async def check_with_related_cards(db, work_id, document):
    from core import related_read_model

    current = current_document(key(work_id)).subquery()
    valid = select(current.c.revision == document.revision).scalar_subquery()
    related = related_read_model.current(True, work_id).scalar_subquery()
    row = (await db.execute(select(valid, related))).one()
    return bool(row[0]), row[1]


def schedule(background, engine, work_id):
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
        if await read_document(db, document_key, allow_stale=False):
            return True
        work = await db.get(CatalogueEntity, work_id)
        if not work or work.kind != 'game':
            return False
        sources = {Source('entity', work_id), Source('game_detail_display', work_id), Source('game_detail_dlc', work_id)}
        details = await work_details(db, work, include_related=False, projection_sources=sources, include_game_characters=False)
        primary = primary_details(work, details['artwork'])
        primary.pop('background_status', None)
        payload = {'details': details, 'primary': primary, 'has_game_children': await has_children(db, work),
                   'releases': await game_releases(db, work, projection_sources=sources)}
        revisions = await observe_sources(db, sources)
        return await publish(db, document_key, revisions, payload)

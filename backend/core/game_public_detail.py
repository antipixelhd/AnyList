"""Public game facts. Credits and viewer state belong to the approved route."""

from fastapi import HTTPException
from sqlalchemy import func, literal, select, text
from sqlalchemy.exc import SQLAlchemyError

from core.game_artwork import ranked_scene
from core.game_content import erotic_game
from core.game_edition_sources import BUNDLE_ALIAS, original_game, steam_store
from core.game_identity_reconciliation import alias_target
from core.game_ratings import critic_fallback, projection
from core.game_read_model import ProviderIdentity
from core.game_release_bundles import original_id
from core.game_tracking import base_work_id
from core.game_types import capabilities
from core.media_details import game_releases, game_source_links, primary_details
from core.read_models import DocumentKey, Source, current_document, observe_sources, publish
from core.tracking_access import require_catalog_access
from models.catalogue import CatalogueEntity, CatalogueIdentity
from models.global_settings import GlobalSettings

_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_PRIMARY = ('id', 'type', 'title', 'overview', 'poster', 'posters', 'backdrop', 'backdrop_mobile',
            'year', 'release_date', 'release_date_precision', 'release_quarter', 'genres', 'platforms')


def key(work_id):
    return DocumentKey('game_detail', str(work_id), 'public', 3)


async def _inputs(db, work_id, viewer):
    anchor = select(literal(1).label('id')).subquery()
    work = CatalogueEntity
    allow_guests = GlobalSettings.enable_logged_out_navigation
    document = current_document(key(work_id)).subquery()
    identities = select(func.jsonb_agg(func.jsonb_build_array(
        CatalogueIdentity.namespace, CatalogueIdentity.external_id))).where(
        CatalogueIdentity.entity_id == work.id, CatalogueIdentity.namespace.in_(('steam.app', 'rawg.game'))
    ).correlate(work).scalar_subquery()
    eligible = (work.id == work_id) & (work.kind == 'game')
    if viewer is None:
        eligible &= allow_guests.is_(True)
    row = (await db.execute(select(work, identities, document.c.payload, allow_guests)
           .select_from(anchor).outerjoin(GlobalSettings, GlobalSettings.id == anchor.c.id)
           .outerjoin(work, eligible).outerjoin(document, work.id.is_not(None)))).one()
    entity, bindings, payload, enabled = row
    require_catalog_access(viewer, bool(enabled))
    return entity, payload, tuple(ProviderIdentity(*binding) for binding in bindings or ())


def _require_public(work):
    if work is None or not capabilities(work.attributes).searchable or erotic_game(work.attributes or {}):
        raise HTTPException(404, 'Game not found')


async def _facts(db, work, *, prepare):
    raw = primary_details(work)
    sources = {Source('entity', work.id), Source('game_detail_display', work.id)}
    payload = {field: raw[field] for field in _PRIMARY if field in raw}
    payload.update(game_class=capabilities(work.attributes).game_class, tracking_available=False,
                   releases=await game_releases(db, work, projection_sources=sources),
                   artwork=raw['artwork'][:8], ranked_scene=ranked_scene(work.attributes or {}))
    if prepare and await db.scalar(_LOCK, {'namespace': 724176, 'id': work.id}):
        for slot in range(2):
            if await db.scalar(_LOCK, {'namespace': 724177, 'id': slot}):
                try:
                    revisions = await observe_sources(db, sources)
                    async with db.begin_nested():
                        await publish(db, key(work.id), revisions, payload)
                except SQLAlchemyError:
                    # The next request can rebuild after a concurrent correction.
                    pass
                break
    return payload


async def _score_data(db, work, identities):
    owner, app = await steam_store(db, work, identities)
    stored = projection(owner, app) or {}
    overall = stored.get('all_time') or {}
    total, positive = overall.get('total'), overall.get('positive')
    ratings = {'steam_app_id': app}
    if type(total) is int and type(positive) is int and total > 0 and 0 <= positive <= total:
        ratings['all_time'] = {'positive': positive, 'total': total}
    critic = stored.get('critic') or {}
    score = critic.get('score')
    if type(score) is not int or not 0 <= score <= 100:
        critic = await critic_fallback(db, work, identities) or {}
        score = critic.get('score')
    if type(score) is int and 0 <= score <= 100:
        ratings['critic'] = {field: critic.get(field) for field in ('score', 'source', 'platform', 'url')}
    return ratings if len(ratings) > 1 else None, app


async def read(db, work_id, viewer=None):
    prepare = not db.in_transaction()
    if prepare:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
    work, payload, identities = await _inputs(db, work_id, viewer)
    if work is None and (canonical := await alias_target(db, work_id)):
        work, payload, identities = await _inputs(db, canonical, viewer)
    if work is None or erotic_game(work.attributes or {}):
        raise HTTPException(404, 'Game not found')
    bundle_redirect = False
    attrs = work.attributes or {}
    if work.id == work_id:
        bundle = (attrs.get(BUNDLE_ALIAS) or {}).get('work_id')
        if attrs.get('game_class') == 'bundle':
            bundle = await original_id(db, work.id) or bundle
        if bundle and bundle != work.id:
            target, target_payload, target_identities = await _inputs(db, bundle, viewer)
            if target is not None:
                work, payload, identities = target, target_payload, target_identities
                bundle_redirect = True
    if capabilities(work.attributes).game_class == 'port':
        parent = await original_game(db, work)
        if parent is None:
            raise HTTPException(404, 'Game not found')
        work, payload, identities = await _inputs(db, parent.id, viewer)
    _require_public(work)
    if capabilities(work.attributes).expansion_page:
        try:
            await base_work_id(db, work)
        except HTTPException:
            raise HTTPException(404, 'Verified base game not found') from None
    if payload is None:
        payload = await _facts(db, work, prepare=prepare)
    ratings, app = await _score_data(db, work, identities)
    result = {**payload, 'subject': {'kind': 'game', 'catalogue_id': work.id},
              'game_bundle_redirect': bundle_redirect, 'game_ratings': ratings,
              'sources': game_source_links(work, (), identities, app=app)}
    if prepare:
        await db.commit()
    return result

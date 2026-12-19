"""Public game facts. Credits and viewer state belong to the approved route."""

from fastapi import HTTPException
from sqlalchemy import func, literal, select, text
from sqlalchemy.exc import SQLAlchemyError

from core.game_artwork import ranked_scene
from core.game_children import eligible_children
from core.game_content import erotic_game
from core.game_edition_sources import BUNDLE_ALIAS, original_game, steam_store
from core.game_identity_reconciliation import alias_target
from core import game_info, game_offers, game_time_to_beat
from core.game_ratings import critic_fallback, projection
from core.game_read_model import ProviderIdentity
from core.game_release_bundles import original_id
from core.game_tracking import base_work_id
from core.game_types import capabilities
from core.media_details import game_releases, game_source_links, primary_details
from core.media_related import catalogue_related, deliver_game_related
from core.read_models import DocumentKey, Source, current_document, observe_sources, publish
from core.tracking_access import require_catalog_access
from models.catalogue import CatalogueEntity, CatalogueIdentity
from models.global_settings import GlobalSettings

_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')
_PRIMARY = ('id', 'type', 'title', 'overview', 'poster', 'posters', 'backdrop', 'backdrop_mobile',
            'year', 'release_date', 'release_date_precision', 'release_quarter', 'genres', 'platforms')


def key(work_id):
    return DocumentKey('game_detail', str(work_id), 'public', 4)


async def _inputs(db, work_id, viewer):
    anchor = select(literal(1).label('id')).subquery()
    work = CatalogueEntity
    allow_guests = GlobalSettings.enable_logged_out_navigation
    document = current_document(key(work_id)).subquery()
    identities = select(func.jsonb_agg(func.jsonb_build_array(
        CatalogueIdentity.namespace, CatalogueIdentity.external_id))).where(
        CatalogueIdentity.entity_id == work.id, CatalogueIdentity.namespace.in_(('steam.app', 'rawg.game', 'igdb.game'))
    ).correlate(work).scalar_subquery()
    eligible = (work.id == work_id) & (work.kind == 'game')
    if viewer is None:
        eligible &= allow_guests.is_(True)
    children = select(eligible_children(work_id, public=True).c.id).exists()
    row = (await db.execute(select(work, identities, document.c.payload, allow_guests, children, GlobalSettings.show_anime)
           .select_from(anchor).outerjoin(GlobalSettings, GlobalSettings.id == anchor.c.id)
           .outerjoin(work, eligible).outerjoin(document, work.id.is_not(None)))).one()
    entity, bindings, payload, enabled, has_children, show_anime = row
    require_catalog_access(viewer, bool(enabled))
    return entity, payload, tuple(ProviderIdentity(*binding) for binding in bindings or ()), has_children, bool(show_anime)


def require_public_game(work):
    if work is None or not capabilities(work.attributes).searchable or erotic_game(work.attributes or {}):
        raise HTTPException(404, 'Game not found')


async def _facts(db, work, *, prepare):
    raw = primary_details(work)
    sources = {Source('game_display', work.id), Source('game_detail_display', work.id)}
    payload = {field: raw[field] for field in _PRIMARY if field in raw}
    payload.update(game_class=capabilities(work.attributes).game_class, tracking_available=False,
                   releases=await game_releases(db, work, projection_sources=sources),
                   artwork=raw['artwork'], ranked_scene=ranked_scene(work.attributes or {}))
    payload.update(await catalogue_related(db, work.id, work.kind, hide_erotic_games=True, all_candidates=True,
                                           projection_sources=sources))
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


async def score_data(db, work, identities=None, *, store=None):
    owner, app = store if store is not None else await steam_store(db, work, identities)
    stored = projection(owner, app) or {}
    ratings = {'steam_app_id': app}
    for part in ('all_time', 'recent'):
        values = stored.get(part) or {}
        total, positive = values.get('total'), values.get('positive')
        if type(total) is int and type(positive) is int and total > 0 and 0 <= positive <= total:
            ratings[part] = {'positive': positive, 'total': total}
    critic = stored.get('critic') or {}
    score = critic.get('score')
    if type(score) is not int or not 0 <= score <= 100:
        critic = await critic_fallback(db, work, identities) or {}
        score = critic.get('score')
    if type(score) is int and 0 <= score <= 100:
        ratings['critic'] = {field: critic.get(field) for field in ('score', 'source', 'platform', 'url')}
    return ratings if len(ratings) > 1 else None


def store_info(work, identities, store, include_requirements):
    owner, app = store
    info = game_info.projection(work, app, identities, owner=owner)
    if not include_requirements:
        game_info.summarize_requirements(info)
    return info


async def read(db, work_id, viewer=None, *, include_requirements=False, country=None):
    prepare = not db.in_transaction()
    if prepare:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
    work, payload, identities, children, show_anime = await _inputs(db, work_id, viewer)
    if work is None and (canonical := await alias_target(db, work_id)):
        work, payload, identities, children, show_anime = await _inputs(db, canonical, viewer)
    if work is None or erotic_game(work.attributes or {}):
        raise HTTPException(404, 'Game not found')
    bundle_redirect = False
    attrs = work.attributes or {}
    if work.id == work_id:
        bundle = (attrs.get(BUNDLE_ALIAS) or {}).get('work_id')
        if attrs.get('game_class') == 'bundle':
            bundle = await original_id(db, work.id) or bundle
        if bundle and bundle != work.id:
            target, target_payload, target_identities, target_children, show_anime = await _inputs(db, bundle, viewer)
            if target is not None:
                work, payload, identities, children = target, target_payload, target_identities, target_children
                bundle_redirect = True
    if capabilities(work.attributes).game_class == 'port':
        parent = await original_game(db, work)
        if parent is None:
            raise HTTPException(404, 'Game not found')
        work, payload, identities, children, show_anime = await _inputs(db, parent.id, viewer)
    require_public_game(work)
    if capabilities(work.attributes).expansion_page:
        try:
            await base_work_id(db, work)
        except HTTPException:
            raise HTTPException(404, 'Verified base game not found') from None
    if payload is None:
        payload = await _facts(db, work, prepare=prepare)
    store = await steam_store(db, work, identities)
    owner, app = store
    ratings = await score_data(db, work, identities, store=store)
    native = next((row.external_id for row in identities if row.namespace == 'igdb.game'), None)
    region = game_offers.overview_region(viewer, country)
    offers = await game_offers.view(db, work, viewer.id if viewer else None, hint=country,
                                   viewer=viewer, store=store, published_only=True) if app and region and (
                                       country or game_offers.loaded_country(viewer)) else None
    if app and offers is None:
        offers = game_offers.empty_view(game_offers.effective_country(None, None), app)
    from core.game_achievements import stored_catalogue
    related = await deliver_game_related(db, payload, show_anime=show_anime)
    result = {**payload, **related, 'subject': {'kind': 'game', 'catalogue_id': work.id},
              'game_bundle_redirect': bundle_redirect, 'game_ratings': ratings,
              'game_rating_status': game_info.READY.copy(), 'game_estimate_status': game_info.READY.copy(),
              'game_info': store_info(work, identities, store, include_requirements),
              'game_info_status': game_info.READY.copy(), 'game_offer_context': offers,
              'prices': offers['offers'] if offers else [],
              'has_game_children': capabilities(work.attributes).independent and children,
              'game_achievement_catalogue': stored_catalogue(work, owner, app),
              'completion_estimates': game_time_to_beat.projection(work, native) if native else None,
              'sources': game_source_links(work, (), identities, app=app)}
    if prepare:
        await db.commit()
    return result

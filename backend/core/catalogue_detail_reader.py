"""Shared catalogue media detail reader for catalogue and page-context routes."""

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from core import catalogue
from core.catalogue_providers import ProviderError
from core.game_access import allowed as games_allowed, require as require_games
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, CharacterAppearance


async def authorize_entity(db, entity, viewer):
    if games_allowed(viewer):
        return
    if entity.kind in ('game', 'release', 'game_collection'):
        require_games(viewer)
    if entity.kind in ('person', 'organization'):
        from models.catalogue import ContributorSearch
        search_row = (await db.execute(
            select(ContributorSearch.screen_count, ContributorSearch.game_work_count)
            .where(ContributorSearch.entity_id == entity.id)
        )).one_or_none()
        if search_row is not None:
            screen_count, game_work_count = search_row
            if game_work_count > 0 and screen_count == 0:
                has_public_id = await db.scalar(select(CatalogueIdentity.id).where(
                    CatalogueIdentity.entity_id == entity.id,
                    CatalogueIdentity.namespace.in_(('tmdb.person', 'tmdb.company', 'tmdb.network')),
                ).limit(1))
                if not has_public_id:
                    require_games(viewer)
            return
    if entity.kind in ('person', 'organization', 'character'):
        work = CatalogueEntity
        credit_game = select(CatalogueCredit.id).join(work, work.id == CatalogueCredit.work_id).where(
            CatalogueCredit.contributor_id == entity.id, work.kind == 'game').exists()
        credit_other = select(CatalogueCredit.id).join(work, work.id == CatalogueCredit.work_id).where(
            CatalogueCredit.contributor_id == entity.id, work.kind != 'game').exists()
        char_game = select(CharacterAppearance.id).join(work, work.id == CharacterAppearance.work_id).where(
            CharacterAppearance.character_id == entity.id, work.kind == 'game').exists()
        char_other = select(CharacterAppearance.id).join(work, work.id == CharacterAppearance.work_id).where(
            CharacterAppearance.character_id == entity.id, work.kind != 'game').exists()
        restricted, public = (await db.execute(select(
            or_(credit_game, char_game),
            or_(
                credit_other,
                char_other,
                select(CatalogueIdentity.id).where(
                    CatalogueIdentity.entity_id == entity.id,
                    CatalogueIdentity.namespace.in_(('tmdb.person', 'tmdb.company', 'tmdb.network')),
                ).exists(),
            ),
        ))).one()
        if restricted and not public:
            require_games(viewer)


def safe_error(error):
    if isinstance(error, catalogue.IdentityConflict):
        return HTTPException(409, str(error))
    return HTTPException(
        422 if error.code in ("unsupported", "invalid_request") else 503,
        detail={"code": error.code},
    )


async def read_media_detail(
    db, entity_id, current_user, background, *, country=None, compact_redirect=False,
    include_requirements=True, prefetched=None,
) -> dict:
    from core import game_offers, game_read_model, related_read_model
    from core.media_details import catalogue_title
    from core.tracking_access import catalog_access

    await catalog_access(db, current_user)
    prepared = games_allowed(current_user)
    viewer_id = current_user.id if current_user else None
    inputs = game_read_model.OverviewInputs()
    use_related = prepared
    if prepared:
        quote_region = game_offers.overview_region(current_user, country)
        inputs = (
            prefetched[0] if prefetched is not None else
            await game_read_model.read_inputs(db, entity_id, viewer_id, quote_region, include_related=use_related)
        )
        work, identities, game_document = inputs[:3]
    else:
        work, identities, game_document = await db.get(CatalogueEntity, entity_id), None, None
    bundle_redirect = False
    if work is None:
        from core.game_identity_reconciliation import alias_target

        canonical = await alias_target(db, entity_id)
        if canonical:
            work = await db.get(CatalogueEntity, canonical)
    elif work.kind == 'game':
        from core.game_edition_sources import BUNDLE_ALIAS, has_private_edition
        from core.game_release_bundles import original_id

        attrs = work.attributes or {}
        alias = attrs.get(BUNDLE_ALIAS)
        target = alias['work_id'] if alias else None
        if attrs.get('game_class') == 'bundle':
            target = await original_id(db, work.id) or target
        if target and (not current_user or not await has_private_edition(db, work.id, current_user.id)):
            work = await db.get(CatalogueEntity, target) or work
            bundle_redirect = work.id != entity_id
    if not work or work.kind not in ('game', 'book'):
        raise HTTPException(404, "Game or book not found")
    await authorize_entity(db, work, current_user)
    metadata_status = None
    related_edges = None
    related_cards = None
    show_related_anime = None
    if work.kind == 'game':
        from core import game_metadata
        from core.game_background import observe_work
        from core.game_edition_sources import original_game
        from core.game_imdb_enrichment import (
            JOB as CREDIT_JOB,
            admit_batch,
            defer_or_status,
            prepared_overview_status,
            request as request_credits,
        )

        loaded_id = entity_id if prepared else None
        settled = False
        pending_admissions = [] if background is not None else None
        prefetched_jobs = None
        # A sparse catalogue record can be identified as a port during enrichment.
        for _ in range(2):
            if (work.attributes or {}).get('game_class') == 'port':
                work = await original_game(db, work)
                if work is None:
                    raise HTTPException(404, 'Game not found')
                await authorize_entity(db, work, current_user)
            if prepared and work.id != loaded_id:
                inputs = await game_read_model.read_inputs(db, work.id, viewer_id, quote_region, include_related=use_related)
                work, identities, game_document = inputs[:3]
                if work is None:
                    raise HTTPException(404, 'Game not found')
                await authorize_entity(db, work, current_user)
                loaded_id = work.id
            if identities is None:
                identities = list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id == work.id)))
            credit_ready = prepared_overview_status(work, identities, inputs.imdb_dataset)
            if not compact_redirect or work.id == entity_id:
                if credit_ready:
                    credit_state = credit_ready
                elif game_document is not None and work.id == loaded_id and not inputs.has_shared_credit and pending_admissions is not None:
                    has_imdb_title = any(row.namespace == 'imdb.title' for row in identities)
                    credit_state = defer_or_status(
                        (inputs.job_headers or {}).get(f'imdb:{CREDIT_JOB}'),
                        kind=CREDIT_JOB, provider='imdb', work_id=work.id,
                        has_imdb_title=has_imdb_title, has_shared_credit=False,
                        pending_admissions=pending_admissions,
                    )
                else:
                    credit_state = await request_credits(db, work.id)
            if game_document is not None and (credit_ready or (work.id == loaded_id and pending_admissions is not None)):
                native = await game_metadata.native_id(db, work, identities)
                metadata_status = game_metadata.prepared_status(work, native, game_metadata.now())
                if metadata_status:
                    settled = True
                    break  # Both source observations and the display document share this statement's snapshot.
            attributes = work.attributes
            service = game_metadata.GameMetadata(async_sessionmaker(db.bind, expire_on_commit=False), scope=db.bind)
            metadata_status, changed = await service.ensure(db, work, identities=identities, wait_seconds=.25)
            if changed:
                await db.refresh(work)
                identities = None
            if changed or work.attributes != attributes:
                game_document = None
            if (work.attributes or {}).get('game_class') != 'port':
                break
        else:
            raise HTTPException(404, 'Game not found')
        if compact_redirect and work.id != entity_id:
            return {
                'type': 'game',
                'subject': {'kind': 'game', 'catalogue_id': work.id},
                'game_bundle_redirect': bundle_redirect,
            }
        if not settled:
            background.add_task(observe_work, work.id, db.bind, viewer_id)
        doc_was_stale = bool(game_document is not None and game_document.stale)
        if game_document is not None:
            from core.local_authority import is_local

            if use_related:
                if settled or (is_local('igdb') and work.id == loaded_id):
                    current, related_cards, show_related_anime = True, inputs.related, inputs.show_anime
                else:
                    current, related_cards = await game_read_model.check_with_related_cards(db, work.id, game_document)
            else:
                current, related_edges = await game_read_model.check_with_related_edges(db, work.id, game_document)
            game_document = game_document.payload if current else None
            if game_document is not None and work.id == loaded_id and pending_admissions is not None:
                prefetched_jobs = inputs.job_headers or {}
        if prepared and (game_document is None or doc_was_stale):
            game_read_model.schedule(background, db.bind, work.id)
        if use_related and prepared and (related_cards is None or inputs.related_stale):
            related_read_model.schedule(background, db.bind, work.id, game=True)
        if identities is None:
            identities = list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id == work.id)))
    if game_document is None:
        inputs = game_read_model.OverviewInputs()
        prefetched_jobs = None
    try:
        data = await catalogue_title(
            db, work, viewer_id, store_country=country, enqueue_offers=True, enqueue_ratings=True,
            enqueue_info=True, enqueue_achievements=True, identities=identities, game_document=game_document,
            related_edges=related_edges, related_cards=related_cards, viewer=current_user,
            viewer_state=inputs.viewer_state, quote=inputs.quote, overview_friends=inputs.friends,
            show_related_anime=show_related_anime, overview_editions=inputs.editions,
            include_requirements=include_requirements,
            prefetched_jobs=prefetched_jobs if work.kind == 'game' else None,
            pending_admissions=pending_admissions if work.kind == 'game' else None,
        )
    except ProviderError as error:
        raise safe_error(error) from None
    if work.kind == 'game':
        if bundle_redirect:
            data['game_bundle_redirect'] = True
        data['game_metadata_status'] = metadata_status
        data['game_credit_status'] = credit_state
        from core.game_time_to_beat import view as time_estimates

        times = await time_estimates(db, work, enqueue=True, identities=identities)
        if pending_admissions:
            background.add_task(admit_batch, db.bind, pending_admissions)
        if prefetched_jobs is None or not settled:
            await db.commit()
        data['completion_estimates'] = times['estimates']
        data['game_estimate_status'] = times['status']
        from core.game_offers import notify_refresh

        notify_refresh(data.get('game_offer_context') or {})
    return data

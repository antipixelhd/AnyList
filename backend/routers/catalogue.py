"""Authenticated shared metadata API; admin-only identity corrections/backfills."""

from core.api_roles import reader
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core import catalogue, settings_store
from core.catalogue_normalize import image
from core.catalogue_normalize import PRIMARY, isbn as valid_isbn
from core.catalogue_providers import (
    ATTRIBUTION,
    CatalogueProviders,
    ProviderError,
    ProviderHTTP,
)
from core.limiter import limiter
from db import get_db, AsyncSessionLocal
from dependencies import get_current_user, get_optional_user, require_admin
from models.users import User
from models.catalogue import (
    CatalogueEntity,
    CatalogueIdentity,
    CatalogueCredit,
    CharacterAppearance,
    CharacterPerformance,
    CatalogueRelationship,
    BookEdition,
    GameRelease,
    SteamPriceSnapshot,
    MetadataSnapshot,
    ScreenCharacter,
)
from schemas_characters import ScreenCharacterDetail, ScreenCharacterList
from core.screen_characters import character_detail
from core.game_access import require as require_games, allowed as games_allowed

router = APIRouter(prefix="/catalogue", tags=["catalogue"])
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]
Caller = Annotated[User, Depends(get_current_user)]
OptionalCaller = Annotated[User | None, Depends(get_optional_user)]
Admin = Annotated[User, Depends(require_admin)]
Provider = Literal["tmdb", "tvdb", "igdb", "hardcover", "rawg", "openlibrary"]
WorkKind = Literal["movie", "series", "game", "book"]


class EntityOut(BaseModel):
    id: int
    kind: str
    name: str
    description: str | None = None
    image_url: str | None = None
    attributes: dict = Field(default_factory=dict)
    field_sources: dict = Field(default_factory=dict)
    model_config = {"from_attributes": True}


class IdentityBinding(BaseModel):
    namespace: str = Field(min_length=1, max_length=80)
    external_id: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=3, max_length=1000)


class PerformanceBinding(BaseModel):
    credit_id: int = Field(gt=0)
    appearance_id: int = Field(gt=0)
    language: str = Field(default="", max_length=80)


class ManualCorrection(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=20000)
    image_url: str | None = Field(default=None, max_length=2000)


async def authorize_entity(db, entity, viewer):
    if games_allowed(viewer):
        return
    if entity.kind in ('game', 'release', 'game_collection'):
        require_games(viewer)
    if entity.kind in ('person', 'organization', 'character'):
        from sqlalchemy import or_
        games = select(CatalogueEntity.id).where(CatalogueEntity.kind == 'game')
        others = select(CatalogueEntity.id).where(CatalogueEntity.kind != 'game')
        credit = CatalogueCredit.contributor_id == entity.id
        character = CharacterAppearance.character_id == entity.id
        restricted, public = (await db.execute(select(
            or_(select(CatalogueCredit.id).where(credit, CatalogueCredit.work_id.in_(games)).exists(),
                select(CharacterAppearance.id).where(character, CharacterAppearance.work_id.in_(games)).exists()),
            or_(select(CatalogueCredit.id).where(credit, CatalogueCredit.work_id.in_(others)).exists(),
                select(CharacterAppearance.id).where(character, CharacterAppearance.work_id.in_(others)).exists(),
                select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id == entity.id,
                    CatalogueIdentity.namespace.in_(('tmdb.person', 'tmdb.company', 'tmdb.network'))).exists())
        ))).one()
        if restricted and not public:
            require_games(viewer)


async def providers(db, user):
    return CatalogueProviders(
        ProviderHTTP(session_factory=AsyncSessionLocal),
        tmdb_key=await settings_store.get_user_tmdb_key(db, user.id),
        tvdb_key=await settings_store.get_user_tvdb_key(db, user.id),
    )


def safe_error(error):
    if isinstance(error, catalogue.IdentityConflict):
        return HTTPException(409, str(error))
    return HTTPException(
        422 if error.code in ("unsupported", "invalid_request") else 503,
        detail={"code": error.code},
    )


@router.get("/providers")
async def provider_sources(current_user: Caller) -> dict:
    return {"providers": ATTRIBUTION}


@router.get("/search")
@limiter.limit("30/minute")
async def search(
    request: Request,
    db: DB,
    current_user: Caller,
    kind: WorkKind,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    provider: Provider | None = None,
    page: Annotated[int, Query(ge=1, le=100)] = 1,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> dict:
    try:
        if kind == 'game':
            require_games(current_user)
        provider = provider or ("openlibrary" if kind == "book" else PRIMARY[kind])
        client = await providers(db, current_user)
        rows = await client.search(provider, kind, q, page, limit)
        return {
            "provider": provider,
            "kind": kind,
            "page": page,
            "results": [{**r, "image_url": image(r.get("image_url"))} for r in rows],
            "attribution": ATTRIBUTION[provider],
        }
    except ProviderError as e:
        raise safe_error(e) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, detail={"code": "unavailable"}) from None


@router.post("/books/lookup/{isbn}")
@limiter.limit("15/minute")
async def lookup_book(
    request: Request,
    isbn: Annotated[str, Path(max_length=30)],
    db: DB,
    current_user: Caller,
) -> dict:
    """Match an edition through a verified ISBN using the key-free provider."""
    value = valid_isbn(isbn, 13) or valid_isbn(isbn, 10)
    if not value:
        raise HTTPException(422, detail={"code": "invalid_request"})
    try:
        client = await providers(db, current_user)
        mapping = await catalogue.resolve_identity(db, f"isbn.{len(value)}", value)
        native = None
        if mapping:
            native = await db.scalar(
                select(CatalogueIdentity.external_id).where(
                    CatalogueIdentity.entity_id == mapping.entity_id,
                    CatalogueIdentity.namespace == "openlibrary.edition",
                )
            )
        native = native or await client.openlibrary_isbn(value)
        return {
            "provider": "openlibrary",
            **await catalogue.refresh_metadata(
                db, client, "openlibrary", "book", native
            ),
        }
    except (ProviderError, catalogue.IdentityConflict) as e:
        raise safe_error(e) from None


@router.get("/resolve")
async def resolve(
    db: DB,
    current_user: Caller,
    namespace: Annotated[str, Query(max_length=80)],
    external_id: Annotated[str, Query(max_length=200)],
) -> dict:
    try:
        mapping = await catalogue.resolve_identity(db, namespace, external_id)
    except catalogue.IdentityConflict as e:
        raise safe_error(e) from None
    if mapping:
        entity = await db.get(CatalogueEntity, mapping.entity_id)
        if entity:
            await authorize_entity(db, entity, current_user)
    return {"entity_id": mapping.entity_id if mapping else None}


@router.post("/refresh/{provider}/{kind}/{external_id}")
@limiter.limit("15/minute")
async def refresh(
    request: Request,
    provider: Provider,
    kind: WorkKind,
    external_id: Annotated[str, Path(max_length=200)],
    db: DB,
    current_user: Caller,
    edition_page: Annotated[int | None, Query(ge=1, le=10000)] = None,
) -> dict:
    if kind == 'game':
        require_games(current_user)
    try:
        return await catalogue.refresh_metadata(
            db,
            await providers(db, current_user),
            provider,
            kind,
            external_id,
            edition_page,
        )
    except (ProviderError, catalogue.IdentityConflict) as e:
        raise safe_error(e) from None


@router.get("/entities/{entity_id}", response_model=EntityOut)
@reader
async def detail(entity_id: int, db: DB, current_user: Caller):
    row = await db.get(CatalogueEntity, entity_id)
    if not row:
        raise HTTPException(404, "Catalogue entity not found")
    await authorize_entity(db, row, current_user)
    out = EntityOut.model_validate(row)
    if row.kind in ("edition", "release"):
        item = await db.get(
            BookEdition if row.kind == "edition" else GameRelease, row.id
        )
        if item:
            fields = (
                (
                    "work_id",
                    "publisher_id",
                    "release_date",
                    "language",
                    "format",
                    "pages",
                )
                if row.kind == "edition"
                else (
                    "work_id",
                    "platform_namespace",
                    "platform_id",
                    "platform_name",
                    "region",
                    "release_date",
                )
            )
            out.attributes = {
                **out.attributes,
                **{field: getattr(item, field) for field in fields},
            }
    return out


@router.get("/characters", response_model=ScreenCharacterList)
async def screen_characters(db: DB, current_user: Caller,
    actor_id: Annotated[int | None, Query(gt=0)] = None,
    work_id: Annotated[int | None, Query(gt=0)] = None,
    page: Annotated[int, Query(ge=1, le=10000)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 30):
    if actor_id is None and work_id is None:
        raise HTTPException(422, "Select an actor or media")
    if work_id is not None:
        work = await db.get(CatalogueEntity, work_id)
        if work:
            await authorize_entity(db, work, current_user)
    query = select(ScreenCharacter.id)
    if actor_id is not None:
        query = query.where(ScreenCharacter.actor_id == actor_id)
    if work_id is not None:
        query = query.where(select(CatalogueCredit.id).where(CatalogueCredit.work_id == work_id,
            CatalogueCredit.screen_character_id == ScreenCharacter.id).exists())
    ids = list(await db.scalars(query.order_by(ScreenCharacter.id).offset((page-1)*limit).limit(limit)))
    return {'page': page, 'limit': limit, 'results': [await character_detail(db, id) for id in ids]}


@router.get("/characters/{character_id}", response_model=ScreenCharacterDetail)
async def screen_character(character_id: Annotated[int, Path(gt=0)], db: DB, current_user: Caller):
    result = await character_detail(db, character_id)
    if result is None:
        raise HTTPException(404, "Character not found")
    return result


@router.get("/entities/{entity_id}/details")
@reader
async def media_detail(entity_id: Annotated[int, Path(gt=0)], db: DB, current_user: OptionalCaller, response:Response, background:BackgroundTasks,
    country:Annotated[str|None,Query(pattern=r'^[A-Za-z]{2}$')]=None, compact_redirect: bool = False,
    include_requirements: bool = True) -> dict:
    response.headers['Cache-Control']='private, no-store'
    return await read_media_detail(db, entity_id, current_user, background, country=country, compact_redirect=compact_redirect,
                                   include_requirements=include_requirements)


async def read_media_detail(db, entity_id, current_user, background, *, country=None, compact_redirect=False,
                            include_requirements=True, prefetched=None) -> dict:
    from core.media_details import catalogue_title
    from core.tracking_access import catalog_access
    from core import game_offers, game_read_model, related_read_model
    await catalog_access(db, current_user)
    prepared = games_allowed(current_user) and game_read_model.enabled()
    viewer_id = current_user.id if current_user else None
    inputs = game_read_model.OverviewInputs()
    use_related = prepared and related_read_model.enabled()
    if prepared:
        quote_region = game_offers.overview_region(current_user, country)
        inputs = (prefetched[0] if prefetched is not None else
                  await game_read_model.read_inputs(db, entity_id, viewer_id, quote_region, include_related=use_related))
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
    metadata_status=None
    related_edges=None
    related_cards=None
    show_related_anime = None
    if work.kind=='game':
        from core import game_metadata
        from core.game_edition_sources import original_game
        from core.game_imdb_enrichment import JOB as CREDIT_JOB, admit_batch, defer_or_status, prepared_overview_status, request as request_credits
        from core.game_background import observe_work
        from sqlalchemy.ext.asyncio import async_sessionmaker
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
                identities=list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==work.id)))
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
            metadata_status,changed=await service.ensure(db,work,identities=identities,wait_seconds=.25)
            if changed:
                await db.refresh(work)
                identities=None
            if changed or work.attributes != attributes:
                game_document = None
            if (work.attributes or {}).get('game_class') != 'port':
                break
        else:
            raise HTTPException(404, 'Game not found')
        if compact_redirect and work.id != entity_id:
            return {'type': 'game', 'subject': {'kind': 'game', 'catalogue_id': work.id},
                    'game_bundle_redirect': bundle_redirect}
        if not settled:
            background.add_task(observe_work, work.id, db.bind, viewer_id)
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
        if prepared and game_document is None:
            game_read_model.schedule(background, db.bind, work.id)
        if use_related and prepared and related_cards is None:
            related_read_model.schedule(background, db.bind, work.id, game=True)
        if identities is None:
            identities=list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==work.id)))
    if game_document is None:
        inputs = game_read_model.OverviewInputs()
        prefetched_jobs = None
    try:
        data = await catalogue_title(
            db, work, viewer_id, store_country=country, enqueue_offers=True, enqueue_ratings=True,
            enqueue_info=True, enqueue_achievements=True, identities=identities, game_document=game_document,
            related_edges=related_edges, related_cards=related_cards, viewer=current_user,
            viewer_state=inputs.viewer_state, quote=inputs.quote, overview_friends=inputs.friends,
            show_related_anime=show_related_anime, overview_editions=inputs.editions, include_requirements=include_requirements,
            prefetched_jobs=prefetched_jobs if work.kind == 'game' else None,
            pending_admissions=pending_admissions if work.kind == 'game' else None,
        )
    except ProviderError as error:
        raise safe_error(error) from None
    if work.kind=='game':
        if bundle_redirect:data['game_bundle_redirect']=True
        data['game_metadata_status']=metadata_status
        data['game_credit_status']=credit_state
        from core.game_time_to_beat import view as time_estimates
        times=await time_estimates(db,work,enqueue=True,identities=identities)
        if pending_admissions:
            background.add_task(admit_batch, db.bind, pending_admissions)
        if prefetched_jobs is None or not settled:
            await db.commit()
        data['completion_estimates']=times['estimates']
        data['game_estimate_status']=times['status']
        from core.game_offers import notify_refresh
        notify_refresh(data.get('game_offer_context') or {})
    return data


@router.get('/entities/{entity_id}/public-details')
async def public_game_details(entity_id: Annotated[int, Path(gt=0, le=2147483647)], db: DB,
                              current_user: OptionalCaller, response: Response, include_requirements: bool = False,
                              country: Annotated[str | None, Query(pattern=r'^[A-Za-z]{2}$')] = None) -> dict:
    from core.game_public_detail import read

    result = await read(db, entity_id, current_user, include_requirements=include_requirements, country=country)
    response.headers['Cache-Control'] = 'private, no-store'
    return result


@router.get("/entities/{entity_id}/{section}")
@reader
async def related(
    entity_id: int,
    section: Literal[
        "identities",
        "credits",
        "characters",
        "performances",
        "editions",
        "releases",
        "relationships",
        "prices",
        "sources",
    ],
    db: DB,
    current_user: Caller,
    page: Annotated[int, Query(ge=1, le=10000)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict:
    entity = await db.get(CatalogueEntity, entity_id)
    if not entity:
        raise HTTPException(404, "Catalogue entity not found")
    await authorize_entity(db, entity, current_user)
    models = {
        "identities": (
            CatalogueIdentity,
            CatalogueIdentity.entity_id == entity_id,
            ["namespace", "external_id", "source"],
        ),
        "credits": (
            CatalogueCredit,
            CatalogueCredit.work_id == entity_id,
            [
                "id",
                "contributor_id",
                "edition_id",
                "role",
                "role_label",
                "character_label",
                "character_image_url",
                "screen_character_id",
                "provider",
                "scope",
                "position",
            ],
        ),
        "characters": (
            CharacterAppearance,
            CharacterAppearance.work_id == entity_id,
            ["id", "character_id", "provider", "attributes"],
        ),
        "performances": (
            CharacterPerformance,
            CharacterPerformance.work_id == entity_id,
            ["id", "credit_id", "appearance_id", "language"],
        ),
        "editions": (
            BookEdition,
            BookEdition.work_id == entity_id,
            [
                "entity_id",
                "publisher_id",
                "release_date",
                "language",
                "format",
                "pages",
            ],
        ),
        "releases": (
            GameRelease,
            GameRelease.work_id == entity_id,
            [
                "entity_id",
                "platform_namespace",
                "platform_id",
                "platform_name",
                "region",
                "release_date",
            ],
        ),
        "relationships": (
            CatalogueRelationship,
            (CatalogueRelationship.source_id == entity_id)
            | (CatalogueRelationship.target_id == entity_id),
            ["source_id", "target_id", "relation", "provider", "attributes"],
        ),
        "prices": (
            SteamPriceSnapshot,
            SteamPriceSnapshot.work_id == entity_id,
            [
                "steam_app_id",
                "country",
                "current",
                "historical_low",
                "historical_low_at",
                "url",
                "fetched_at",
            ],
        ),
        "sources": (
            MetadataSnapshot,
            MetadataSnapshot.entity_id == entity_id,
            [
                "provider",
                "kind",
                "external_id",
                "coverage",
                "fetched_at",
                "expires_at",
                "error_code",
                "next_attempt_at",
            ],
        ),
    }
    model, condition, fields = models[section]
    if not games_allowed(current_user):
        if section == 'relationships':
            permitted = select(CatalogueEntity.id).where(CatalogueEntity.kind.not_in(('game', 'release', 'game_collection')))
            condition = condition & model.source_id.in_(permitted) & model.target_id.in_(permitted)
        elif section == 'sources':
            condition = condition & (model.provider != 'imdb')
    pk = list(model.__table__.primary_key)[0]
    rows = (
        (
            await db.execute(
                select(model)
                .where(condition)
                .order_by(pk)
                .offset((page - 1) * limit)
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    out = [{field: getattr(row, field) for field in fields} for row in rows[:limit]]
    return {"results": out, "page": page, "has_more": len(rows) > limit}


@router.post("/entities/{entity_id}/identities")
async def bind(
    entity_id: int, body: IdentityBinding, db: DB, current_user: Admin
) -> dict:
    try:
        await catalogue.write_lock(db)
        mapping = await catalogue.bind_identity(
            db,
            entity_id,
            body.namespace,
            body.external_id,
            "reviewed",
            {"reviewer_id": current_user.id, "reason": body.reason},
        )
        await db.commit()
        return {
            "entity_id": mapping.entity_id,
            "namespace": mapping.namespace,
            "external_id": mapping.external_id,
        }
    except catalogue.IdentityConflict as e:
        await db.rollback()
        raise safe_error(e) from None


@router.patch("/entities/{entity_id}", response_model=EntityOut)
async def correct(entity_id: int, body: ManualCorrection, db: DB, current_user: Admin):
    await catalogue.write_lock(db)
    row = await db.get(CatalogueEntity, entity_id)
    if not row:
        raise HTTPException(404, "Catalogue entity not found")
    if body.image_url and not image(body.image_url):
        raise HTTPException(422, "Artwork must be an HTTPS URL")
    changes = body.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is None:
        raise HTTPException(422, "Name cannot be null")
    for field, value in changes.items():
        setattr(row, field, value)
    row.protected_fields = sorted(set(row.protected_fields or []) | set(changes))
    row.field_sources = {
        **(row.field_sources or {}),
        **{field: "manual" for field in changes},
    }
    await db.commit()
    return row


@router.post("/performances")
async def performance(body: PerformanceBinding, db: DB, current_user: Admin) -> dict:
    try:
        await catalogue.write_lock(db)
        row = await catalogue.link_performance(
            db, body.credit_id, body.appearance_id, body.language
        )
        await db.commit()
        return {"id": row.id}
    except catalogue.IdentityConflict as e:
        await db.rollback()
        raise safe_error(e) from None


@router.delete("/performances/{performance_id}")
async def remove_performance(
    performance_id: Annotated[int, Path(gt=0)], db: DB, current_user: Admin
) -> dict:
    if not await catalogue.unlink_performance(db, performance_id):
        raise HTTPException(404, "Performance link not found")
    await db.commit()
    return {"deleted": True}


@router.post("/backfill")
async def backfill(
    db: DB,
    current_user: Admin,
    media_cursor: Annotated[int, Query(ge=0)] = 0,
    show_cursor: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict:
    return await catalogue.backfill_legacy(db, media_cursor, show_cursor, limit)


@router.post("/entities/{entity_id}/steam-prices/{appid}")
@limiter.limit("10/minute")
async def prices(
    request: Request,
    entity_id: int,
    appid: Annotated[str, Path(pattern=r"^[1-9][0-9]{0,18}$")],
    db: DB,
    current_user: Caller,
    country: Annotated[str|None, Query(pattern=r"^[A-Za-z]{2}$")] = None,
) -> dict:
    entity = await db.get(CatalogueEntity, entity_id)
    if not entity:
        raise HTTPException(404, "Catalogue entity not found")
    await authorize_entity(db, entity, current_user)
    try:
        from core.game_offers import country as effective_country, loaded_country
        selected=await effective_country(db,current_user.id,country,saved=loaded_country(current_user))
        return await catalogue.refresh_prices(
            db, await providers(db, current_user), entity_id, appid, selected['country']
        )
    except (ProviderError, catalogue.IdentityConflict) as e:
        raise safe_error(e) from None

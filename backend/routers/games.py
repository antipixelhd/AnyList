"""Catalogue-keyed game tracking. Visibility preferences are presentation only."""
from core.api_roles import reader
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query,Response,Request
from pydantic import BaseModel, Field
from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from core import backloggd_import
from core.catalogue_providers import ProviderError
from core import game_tracking as tracking
from core import game_profile_list, list_categories, profile_list_read_model
from core.game_types import capabilities
from core.game_access import approved_games_viewer, allowed as games_allowed
from core.tracking_access import profile_access, profile_header
from core.tracking_access import catalog_access
from core.catalogue import IdentityConflict
from db import get_db
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user_or_api_key, require_admin
from models import User
from models.profile import UserProfileData
from models.catalogue import CatalogueEntity
from models.games import GameAchievement, GameAchievementUnlock, GameChildState, GameEntry, GameFavorite
from schemas_games import (AchievementOut, AchievementPage, ChildPatch, FavoritePatch, GameBannerArtworkId,
                           GameEntryOut, GameListOut, GameListProfile, GameListIndexOut, GamePlayingOut, GamePatch, GameStateBatch, GameStatus, GameFavoriteOrder)
from schemas_game_statistics import GameStatsResponse,GameStatsSection,GameStatsSort
from core.limiter import limiter

router = APIRouter(prefix='/tracking/games', tags=['games'])
approved_router = APIRouter(dependencies=[Depends(approved_games_viewer)])
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]
Reader = Annotated[User, Depends(get_current_user_or_api_key)]
Writer = Annotated[User, Depends(get_current_user)]
Viewer = Annotated[User | None, Depends(get_optional_user_or_api_key)]
async def canonical_game_id(work_id: Annotated[int, Path(gt=0)], db: DB) -> int:
    from core.game_identity_reconciliation import alias_target
    return await alias_target(db, work_id) or work_id


WorkId = Annotated[int, Depends(canonical_game_id)]
Admin = Annotated[User, Depends(require_admin)]


async def visible_game(db, work_id, viewer, response):
    response.headers['Cache-Control'] = 'private, no-store'
    approved = games_allowed(viewer)
    if not approved:
        await catalog_access(db, viewer)
    work = await tracking.work(db, work_id)
    if not approved:
        from core.game_public_detail import require_public_game
        require_public_game(work)
    return work, approved


def backloggd_preview_owner(request: Request, viewer: Writer) -> User:
    request.state.backloggd_owner = str(viewer.id)
    return viewer


@approved_router.post('/import/backloggd/preview')
@limiter.limit('4/minute', key_func=lambda request: request.state.backloggd_owner)
async def preview_backloggd(request: Request, db: DB,
                           viewer: Annotated[User, Depends(backloggd_preview_owner)]) -> backloggd_import.ImportSummary:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > backloggd_import.MAX_BYTES:
            raise HTTPException(413, 'Choose a JSON file up to 5 MB.')
        data.extend(chunk)
    try:
        rows = await run_in_threadpool(backloggd_import.parse_export, data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        return await backloggd_import.preview(db, viewer.id, rows)
    except ProviderError as exc:
        raise HTTPException(503, 'The Games catalogue is temporarily unavailable. Try the upload again.') from exc


@approved_router.post('/import/backloggd')
async def import_backloggd(body: backloggd_import.ImportSelection, db: DB, viewer: Writer) -> backloggd_import.ImportSummary:
    return await backloggd_import.apply(db, viewer.id, body.games)


class BannerChoice(BaseModel):
    model_config={'extra':'forbid'}
    image:str|None=Field(default=None,max_length=2048)
    artwork_id: GameBannerArtworkId | None = None


class SavedBanner(BaseModel):
    pinned_banner: str | None
    pinned_banner_artwork_id: GameBannerArtworkId | None = Field(default=None, exclude_if=lambda value: value is None)


@approved_router.put('/works/{work_id}/banner')
async def save_game_banner(work_id:WorkId,body:BannerChoice,db:DB,viewer:Writer) -> SavedBanner:
    from models import UserProfileData
    from core.catalogue_normalize import image
    from core.game_artwork import asset_url, banner_artwork_id, igdb_artwork_id, set_banner
    await tracking.work(db,work_id)
    if body.image and not image(body.image):raise HTTPException(422,'Choose an HTTPS artwork image')
    igdb = igdb_artwork_id(body.image)
    if body.artwork_id and body.artwork_id != igdb and not (
            body.artwork_id.startswith('steamgriddb.hero:') and asset_url(body.image)):
        raise HTTPException(422, 'Artwork identity does not match the image provider')
    # Account lock also serializes creating a profile and independent game pins.
    await db.execute(select(User.id).where(User.id==viewer.id).with_for_update())
    profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==viewer.id).with_for_update())
    if not profile:profile=UserProfileData(user_id=viewer.id);db.add(profile)
    profile.game_banners = set_banner(profile.game_banners, work_id, body.image, body.artwork_id or igdb)
    saved_artwork = banner_artwork_id(profile.game_banners, work_id)
    await db.commit()
    return SavedBanner(pinned_banner=body.image, pinned_banner_artwork_id=saved_artwork)


@approved_router.get('/works/{work_id}/editions')
@reader
async def game_editions(work_id:WorkId,db:DB,viewer:Reader,response:Response) -> dict:
    from core.game_editions import GameEditions
    from core.game_source_cache import session_factory
    from core.catalogue_providers import ProviderError
    await tracking.work(db,work_id)
    sessions=session_factory(db.bind)
    await db.close()  # Optional provider work never holds the request's SQL connection.
    response.headers['Cache-Control']='private, no-store'
    try:return await GameEditions(sessions).read(work_id)
    except ProviderError:raise HTTPException(503,'Edition information is temporarily unavailable') from None


@approved_router.get('/works/{work_id}/background')
@reader
async def game_background(work_id:WorkId,db:DB,viewer:Reader,response:Response,animated:bool=False,
        provider:Literal['steamgriddb','igdb']='steamgriddb') -> dict:
    from core.game_artwork import banner_artwork_column, images,cycling,list_editor_hero
    from core.media_details import primary_details
    work=await tracking.work(db,work_id)
    # IGDB primary scenes are already cached: mobile needs no banner fan-out.
    rows,state=([],{'state':'ready'}) if provider=='igdb' else await images(db,work,'heroes_animated' if animated else 'heroes')
    rows=rows[:15]
    primary=primary_details(work)
    if provider=='igdb' and not primary['backdrop_mobile']:
        rows,state=await images(db,work,'heroes')
        rows=rows[:15]
        primary=primary_details(work)
    from models import UserProfileData
    banners = UserProfileData.game_banners
    saved = (await db.execute(select(banners[str(work_id)].astext, banner_artwork_column(banners, str(work_id)))
        .where(UserProfileData.user_id == viewer.id))).one_or_none()
    pinned, artwork_id = saved if saved else (None, None)
    response.headers['Cache-Control'] = 'private, no-store'
    selected = SavedBanner(pinned_banner=pinned, pinned_banner_artwork_id=artwork_id if pinned else None).model_dump()
    banner_ids = {row['url']: f"steamgriddb.hero:{row['id']}" for row in rows
        if type(row.get('id')) is int and 0 < row['id'] < 10**16}
    editor_hero=list_editor_hero(work,pinned or primary['backdrop'])
    if provider=='igdb':
        scenes=primary['backdrop_fallbacks'] or [row['url'] for row in rows]
        return {**primary,**selected,'backdrop':pinned or primary['backdrop_mobile'],'editor_hero':editor_hero,
            'banners':scenes,'cycle_banners':scenes[:6],'background_status':state,
            **({'banner_artwork_ids': banner_ids} if banner_ids else {})}
    return {**primary,**selected,'backdrop':pinned or (rows[0]['url'] if animated and rows else primary['backdrop']),'editor_hero':editor_hero,
        'banners':[row['url'] for row in rows],
        'cycle_banners':cycling(rows),
        **({'banner_artwork_ids': banner_ids} if banner_ids else {}),
        'background_status':state}


@approved_router.get('/works/{work_id}/images')
@reader
async def game_images(work_id:WorkId,db:DB,viewer:Reader) -> dict:
    from core.game_artwork import images
    from core.media_details import primary_details
    from core.media_images import unique_images
    work=await tracking.work(db,work_id)
    rows,state=await images(db,work,'grids')
    primary=primary_details(work)
    alternatives=unique_images([row['url'] for row in rows],limit=None)
    from core.media_images import image_key
    alternatives=[url for url in alternatives if image_key(url)!=image_key(primary['poster'] or '')][:10]
    return {**primary,'posters':unique_images([primary['poster'],*alternatives],limit=None),
        'image_status':state}


@approved_router.get('/users/{username}/statistics')
@reader
async def game_statistics(username:str,response:Response,db:DB,viewer:Reader,section:GameStatsSection='overview',
    sort:GameStatsSort='count',page:Annotated[int,Query(ge=1,le=5000)]=1,
    generation:Annotated[int|None,Query(ge=1)]=None,include_sorts:bool=False) -> GameStatsResponse:
    from core.game_statistics import read,GameStatisticsChanged
    response.headers['Cache-Control']='private, no-store'
    try:result=await read(db,username,viewer,section,sort=sort,page=page,generation=generation,include_sorts=include_sorts)
    except GameStatisticsChanged:raise HTTPException(409,'Game statistics changed. Refresh to continue.') from None
    return GameStatsResponse.model_validate(result)


@router.get('/works/{work_id}/offers')
@reader
async def game_offers(work_id:WorkId,db:DB,viewer:Viewer,response:Response,
    country:Annotated[str|None,Query(pattern=r'^[A-Za-z]{2}$')]=None) -> dict:
    from core.game_offers import view,notify_refresh
    from core.catalogue_providers import ProviderError
    work, approved = await visible_game(db, work_id, viewer, response)
    try:result=await view(db,work,viewer.id if viewer else None,hint=country,enqueue=approved,
                          viewer=viewer,published_only=not approved)
    except ProviderError:raise HTTPException(422,'Invalid store country') from None
    if approved:
        await db.commit()
        notify_refresh(result)
    return result


@router.get('/works/{work_id}/ratings')
@reader
async def game_ratings(work_id:WorkId,db:DB,viewer:Viewer,response:Response) -> dict:
    from core.game_ratings import view
    work, approved = await visible_game(db, work_id, viewer, response)
    if not approved:
        from core.game_public_detail import score_data
        return {'ratings': await score_data(db, work), 'status': {'state': 'ready', 'pending': False}}
    result=await view(db,work,enqueue=True)
    await db.commit()
    return result


@approved_router.get('/people/{native}/imdb')
@reader
async def imdb_person_status(native: Annotated[str,Path(pattern=r'^nm[0-9]+$',max_length=30)],db:DB,viewer:Reader,
    work_id:Annotated[list[Annotated[int,Field(gt=0)]],Query(max_length=100)]=[],
    kind:Literal['actor','staff']='actor') -> dict:
    from core.game_imdb_person import view
    from core.catalogue import resolve_identity
    identity=await resolve_identity(db,'imdb.person',native)
    if not identity:raise HTTPException(404,'Person not found')
    # Status-only polls neither enqueue more people nor read raw filmographies.
    result=await view(db,native,include_profile=False)
    from core.game_bulk import status as bulk_status
    person=await db.get(CatalogueEntity,identity.entity_id)
    result=await bulk_status(db,person.canonical_person_id or person.id,kind,result)
    if work_id:
        from core.game_contributor_works import role_captions
        person=await db.get(CatalogueEntity,identity.entity_id)
        result['roles']=await role_captions(db,person.canonical_person_id or person.id,kind,set(work_id))
        result['characters_pending']=any(row.get('characters_pending') for row in result['roles'])
    return result


class PersonImageBatch(BaseModel):
    ids:list[Annotated[int,Field(gt=0,strict=True)]]=Field(min_length=1,max_length=16)


@approved_router.post('/people/images')
async def game_person_images(body:PersonImageBatch,db:DB,viewer:Reader) -> dict:
    from core.game_person_images import portraits
    return await portraits(db,list(dict.fromkeys(body.ids)))


@approved_router.get('/companies/{company_id}/works/status')
@reader
async def company_works_status(company_id:Annotated[int,Path(gt=0)],db:DB,viewer:Reader) -> dict:
    from core.game_company_works import status
    result=await status(db,company_id)
    if not result:raise HTTPException(404,'Company source not found')
    from core.game_bulk import status as bulk_status
    return await bulk_status(db,company_id,'studio',result)


@approved_router.get('/people/{native}/imdb/titles')
@reader
async def imdb_person_titles(native: Annotated[str,Path(pattern=r'^nm[0-9]+$',max_length=30)],db:DB,viewer:Admin,
        page:Annotated[int,Query(ge=1,le=500)]=1,q:Annotated[str,Query(max_length=100)]='',
        scope:Literal['unmapped','all']='unmapped',
        generation:Annotated[str|None,Query(pattern=r'^[0-9a-f]{32}$')]=None,
        bindings:Annotated[str|None,Query(pattern=r'^(?:[0-9a-f]{32}|none)$')]=None) -> dict:
    from core.game_imdb_review import review_titles,ReviewChanged
    try:result=await review_titles(db,native,page=page,query=q.strip(),scope=scope,generation=generation,bindings=bindings)
    except ReviewChanged as error:raise HTTPException(409,str(error)) from None
    if result is None:raise HTTPException(404,'Person not found')
    return result


@approved_router.get('/people/{native}/imdb/titles/{title_id}')
@reader
async def imdb_person_title(native: Annotated[str,Path(pattern=r'^nm[0-9]+$',max_length=30)],
        title_id:Annotated[str,Path(pattern=r'^tt[0-9]+$',max_length=30)],db:DB,viewer:Admin,
        generation:Annotated[str|None,Query(pattern=r'^[0-9a-f]{32}$')]=None) -> dict:
    from core.game_imdb_review import review_titles,ReviewChanged
    try:result=await review_titles(db,native,title_id=title_id,scope='all',generation=generation)
    except ReviewChanged as error:raise HTTPException(409,str(error)) from None
    if not result:raise HTTPException(404,'Person not found')
    if not result['ready']:raise HTTPException(409,'Cached credits are being prepared. Refresh this review.')
    if not result['results']:raise HTTPException(404,'Game title not found in this cached connection')
    return {'person':result['person'],'generation':result['generation'],'title':result['results'][0]}


async def request_game_metadata(work_id,engine):
    import logging
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from core.game_imdb_enrichment import request
    try:
        async with async_sessionmaker(engine,expire_on_commit=False)() as db:
            await request(db,work_id)
            from core.game_time_to_beat import view as estimates
            work=await db.get(CatalogueEntity,work_id)
            if work:await estimates(db,work,enqueue=True)
            if work:
                from core.game_achievements import view as achievement_catalogue
                await achievement_catalogue(db,work,enqueue=True)
            await db.commit()
    except Exception:
        # Tracking already committed. Metadata admission must not turn a
        # successful personal write into a misleading optimistic rollback.
        logging.getLogger(__name__).warning('Game metadata could not be queued')


@approved_router.get('/works/{work_id}/time-to-beat')
@reader
async def game_completion_estimates(work_id:WorkId,db:DB,viewer:Reader) -> dict:
    from core.game_time_to_beat import view
    work=await tracking.work(db,work_id)
    result=await view(db,work,enqueue=True)
    await db.commit()
    return result


@router.get('/works/{work_id}/info')
@reader
async def game_store_info(work_id:WorkId,db:DB,viewer:Viewer,response:Response,country:Annotated[str|None,Query(min_length=2,max_length=2)]=None,
                          include_requirements:bool=True) -> dict:
    from core.game_info import view
    from core.game_offers import country as effective_country, loaded_country
    from core.catalogue_providers import ProviderError
    work, approved = await visible_game(db, work_id, viewer, response)
    try:region=await effective_country(db,viewer.id if viewer else None,country,saved=loaded_country(viewer))
    except ProviderError:raise HTTPException(422,'Invalid country') from None
    if approved:
        result=await view(db,work,enqueue=True,include_requirements=include_requirements)
        await db.commit()
    else:
        from core.game_info import READY
        from core.game_public_detail import store_info
        from core.game_edition_sources import steam_store
        from models.catalogue import CatalogueIdentity
        identities = list(await db.scalars(select(CatalogueIdentity).where(
            CatalogueIdentity.entity_id == work.id, CatalogueIdentity.namespace.in_(('steam.app', 'igdb.game')))))
        store = await steam_store(db, work, identities)
        result = {'info': store_info(work, identities, store, include_requirements), 'status': READY.copy()}
    return {**result,'country':region['country'],'country_source':region['source']}


@approved_router.get('/works/{work_id}/credits')
@reader
async def game_credits(work_id: WorkId, db: DB, viewer: Reader, request_context:Request,
        revision:Annotated[str|None,Query(max_length=64)]=None) -> dict:
    from core.media_details import work_details
    from core.game_imdb_enrichment import request,status
    from core.game_credit_updates import revision as current_revision,wait_for_revision,Disconnected
    work=await tracking.work(db,work_id)
    state=await request(db,work_id)
    await db.commit()
    token,waitable=await current_revision(db,work_id)
    await db.commit()
    if revision==token and waitable:
        try:
            admitted=await wait_for_revision(db.bind,work_id,token,disconnected=request_context.is_disconnected)
        except Disconnected:
            raise HTTPException(499,'Request cancelled') from None
        # Approval may change while this read is held. Never reuse viewer data
        # from another subscriber or project against the old ORM snapshot.
        fresh_viewer=await db.get(User,viewer.id,populate_existing=True)
        from core.game_access import require
        require(fresh_viewer)
        await db.refresh(work)
        state=await status(db,work_id)
        token,waitable=await current_revision(db,work_id)
        waitable=waitable and admitted
    details=await work_details(db,work,extras=False)
    return {'people':details['people'],'organizations':details['organizations'],
        'game_characters':details.get('game_characters',[]),'character_status':state,
        'game_credit_status':state,'credit_updates':{'revision':token,'waitable':waitable}}


@approved_router.get('/works/{work_id}/metadata')
@reader
async def game_metadata_status(work_id:WorkId,db:DB,viewer:Reader,
    primary:bool=False,revision:Annotated[str|None,Query(max_length=100)]=None) -> dict:
    from core.game_metadata import GameMetadata
    from sqlalchemy.ext.asyncio import async_sessionmaker
    work=await tracking.work(db,work_id)
    service=GameMetadata(async_sessionmaker(db.bind,expire_on_commit=False),scope=db.bind)
    # The browser's primary read joins publication, with its SQL connection released.
    # Ready data need not wait for another browser polling interval. Warm reads
    # still return immediately and never acquire optional character payloads.
    state,_=await service.ensure(db,work,wait_seconds=15 if primary else 2)
    if primary and state['primary_ready'] and state.get('primary_revision')!=revision:
        from core.media_details import game_primary_details
        await db.refresh(work)
        return {**state,'primary':await game_primary_details(db,work)}
    return state


@approved_router.get('/works/{work_id}/primary')
@reader
async def game_primary(work_id:WorkId,db:DB,viewer:Reader,response:Response) -> dict:
    from core.media_details import game_primary_details
    response.headers['Cache-Control']='private, no-store'
    return await game_primary_details(db,await tracking.work(db,work_id))


class IMDbBindingReview(BaseModel):
    imdb_id: str = Field(pattern=r'^tt[0-9]+$',max_length=30)
    reason: str = Field(min_length=3,max_length=1000)
    confirmed_game_and_edition: Literal[True]


@approved_router.get('/works/{work_id}/imdb')
@reader
async def imdb_binding(work_id: WorkId, db: DB, viewer: Reader) -> dict:
    from core.game_imdb_bindings import context, binding_view
    from core.game_imdb_enrichment import status
    try:work,native,binding,_=await context(db,work_id)
    except IdentityConflict as error:raise HTTPException(409,str(error)) from None
    selected=binding_view(binding) if binding else None
    if selected and not viewer.is_admin:selected.pop('evidence',None)
    return {'game':{'id':work.id,'name':work.name,'igdb_id':native,
        'igdb_slug':(work.attributes or {}).get('igdb_slug'),
        'release_date':(work.attributes or {}).get('release_date'),
        'game_class':(work.attributes or {}).get('game_class')},
        'binding':selected,
        'credit_status':await status(db,work_id)}


@approved_router.get('/works/{work_id}/imdb/candidates')
@reader
async def imdb_candidates(work_id: WorkId, db: DB, viewer: Admin,
        q: Annotated[str, Query(min_length=2,max_length=100)]) -> dict:
    from core.game_imdb_source import IMDbGameSource
    from core.catalogue_providers import ProviderHTTP, ProviderError
    from sqlalchemy.ext.asyncio import async_sessionmaker
    await tracking.work(db,work_id)
    sessions=async_sessionmaker(db.bind,expire_on_commit=False)
    await db.close()
    try:return {'results':await IMDbGameSource(ProviderHTTP(session_factory=sessions)).candidates(q)}
    except ProviderError as error:raise HTTPException(503,'IMDb candidates are temporarily unavailable') from error


@approved_router.get('/works/{work_id}/imdb/candidates/{title_id}')
@reader
async def imdb_candidate(work_id: WorkId,title_id: Annotated[str,Path(pattern=r'^tt[0-9]+$',max_length=30)],
        db: DB,viewer: Admin) -> dict:
    from core.game_imdb_source import IMDbGameSource
    from core.catalogue_providers import ProviderHTTP, ProviderError
    from sqlalchemy.ext.asyncio import async_sessionmaker
    await tracking.work(db,work_id)
    sessions=async_sessionmaker(db.bind,expire_on_commit=False)
    await db.close()
    try:return await IMDbGameSource(ProviderHTTP(session_factory=sessions)).title(title_id)
    except ProviderError as error:
        raise HTTPException(409 if error.code=='identity_conflict' else 503,
            'Select a verified IMDb video game' if error.code=='identity_conflict' else 'IMDb is temporarily unavailable') from None


@approved_router.post('/works/{work_id}/imdb')
async def review_imdb(work_id: WorkId,body:IMDbBindingReview,db:DB,viewer:Admin) -> dict:
    from core.game_imdb_bindings import GameIMDbBindings
    from core.catalogue import IdentityConflict
    from core.catalogue_providers import ProviderError
    from core.game_imdb_enrichment import request
    from sqlalchemy.ext.asyncio import async_sessionmaker
    await tracking.work(db,work_id)
    sessions=async_sessionmaker(db.bind,expire_on_commit=False)
    await db.close()
    try:
        result=await GameIMDbBindings(sessions).review(work_id,body.imdb_id,viewer.id,body.reason)
    except (IdentityConflict,ProviderError) as error:
        raise HTTPException(409 if isinstance(error,IdentityConflict) or error.code=='identity_conflict' else 503,
            str(error) if isinstance(error,IdentityConflict) else 'IMDb identity could not be verified') from None
    await request(db,work_id)
    await db.commit()
    return result


@router.get('/search')
@reader
async def search_games(db: DB, viewer: Viewer, response: Response,
                       q: Annotated[str, Query(min_length=2, max_length=100)]) -> dict:
    from core import game_discovery
    from core.catalogue_providers import ProviderError
    await catalog_access(db, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    if len(q.strip()) < 2:
        raise HTTPException(422, 'Enter at least two characters')
    try:
        from core.game_content import hide_erotic_games
        hide_erotic=await hide_erotic_games(db,viewer.id) if games_allowed(viewer) else True
        await db.close()
        return await game_discovery.search(db, q.strip(),hide_erotic_games=hide_erotic)
    except ProviderError:
        raise HTTPException(503, 'Game search is temporarily unavailable') from None


@approved_router.post('/warm/{namespace}/{identifier}',status_code=204)
@limiter.limit('12/minute')
async def warm_game(request:Request,namespace:Literal['work','igdb'],
        identifier:Annotated[int,Path(gt=0,le=2147483647)],db:DB,viewer:Reader,response:Response):
    from core.game_metadata import GameMetadata,native_id
    from core.game_work import work_context,Priority
    from sqlalchemy.ext.asyncio import async_sessionmaker
    await catalog_access(db,viewer)
    native=str(identifier)
    if namespace=='work':
        work=await tracking.work(db,await canonical_game_id(identifier,db))
        native=await native_id(db,work)
    if native:
        # Speculation yields to clicks; demand promotes the existing job later.
        with work_context(Priority.FINISH):
            await GameMetadata(async_sessionmaker(db.bind,expire_on_commit=False),scope=db.bind).warm(db,native)
    response.headers['Cache-Control']='private, no-store'
    response.status_code=204
    return response


@router.post('/resolve/{igdb_id}')
async def resolve_game(igdb_id: Annotated[int,Path(gt=0,le=2147483647)], db: DB, viewer: Viewer,
                       response: Response) -> dict:
    from core.game_metadata import GameMetadata
    from core.catalogue_providers import ProviderError
    from sqlalchemy.ext.asyncio import async_sessionmaker
    await catalog_access(db, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    sessions=async_sessionmaker(db.bind,expire_on_commit=False)
    approved=games_allowed(viewer)
    try:identifier=await GameMetadata(sessions,scope=db.bind).resolve(db,str(igdb_id),prepare_cast=approved)
    except ProviderError:raise HTTPException(503,'Game details are temporarily unavailable') from None
    if not identifier:
        raise HTTPException(503, 'Game details are still loading. Please try again.')
    entity = await tracking.work(db, identifier)
    if not approved:
        from core.game_public_detail import require_public_game
        require_public_game(entity)
    caps = capabilities(entity.attributes)
    if not caps.searchable:
        raise HTTPException(422, 'This add-on does not have a separate game page')
    if caps.game_class == 'bundle':
        from core.game_release_bundles import original_id
        identifier = await original_id(db, identifier) or identifier
    return {'id': identifier}


@router.get('/browse/facets')
@reader
async def browse_facets(db: DB, viewer: Viewer, response: Response) -> dict:
    from core.game_browse_sources import GameBrowseSources
    from core.catalogue_providers import ProviderError
    await catalog_access(db, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    await db.close()
    try:
        return await GameBrowseSources().facets()
    except ProviderError:
        raise HTTPException(503, 'Game filters are temporarily unavailable') from None


@router.get('/browse/sections')
@reader
async def browse_game_sections(db: DB, viewer: Viewer, response: Response, unfiltered: bool = False) -> dict:
    """Serve all prepared main Games Browse shelves in one read."""
    from core import game_browse, game_browse_policy

    await catalog_access(db, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    viewer_id = viewer.id if viewer else None
    approved = games_allowed(viewer)
    saved = await game_browse_policy.viewer_preferences(db, viewer_id)
    return await game_browse.prepared_sections(db, viewer_id, approved=approved, saved=saved, unfiltered=unfiltered)


@router.get('/browse')
@reader
async def browse_games(db: DB, viewer: Viewer, background:BackgroundTasks, response:Response,
        category: Literal['trending','most_played','sellers','newest','popular','score'] = 'trending',
        genres: Annotated[str, Query(max_length=1000)] = '',
        platforms: Annotated[str, Query(max_length=5000)] = '',
        start: str | None = None, end: str | None = None,
        q: Annotated[str, Query(max_length=100)] = '',
        timeline: bool = False,
        status: Literal['released','upcoming'] | None = None,
        today: Annotated[str | None, Query(max_length=10)] = None,
        unfiltered: bool = False,
        min_metacritic: Annotated[int, Query(ge=0,le=100)] = 0,
        min_igdb_score: Annotated[int, Query(ge=0,le=100)] = 0,
        limit: Annotated[int, Query(ge=1,le=48)] = 24,
        preview: bool = False, cursor: Annotated[str | None, Query(max_length=512)] = None) -> dict:
    from core import game_browse
    from core import game_browse_policy
    from core.catalogue_providers import ProviderError
    from core.local_authority import is_local
    await catalog_access(db, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    viewer_id = viewer.id if viewer else None
    approved = games_allowed(viewer)
    saved = await game_browse_policy.viewer_preferences(db, viewer_id)
    hide_erotic = not approved or saved.get('hide_erotic_games') is not False
    policy = game_browse_policy.policy(saved, upcoming=status=='upcoming',
        released=status=='released' or status is None and (timeline or category=='newest'),
        unfiltered=unfiltered)
    service = game_browse.GameBrowse()
    try:
        options = {}
        if preview:
            from core.game_local_browse import browse_preview, local_facets
            if (not is_local('igdb') or len(q.strip()) < 2 or timeline or cursor
                    or min_metacritic or min_igdb_score or unfiltered):
                return {'results': []}
            # Never initiate a cold reference rebuild while the user is typing.
            facet = (await local_facets(service.sources.cache.sessions, cached_only=True)
                     if genres or platforms else {'genres': [], 'platform_groups': []})
            if facet is None:
                return {'results': []}
            options['facet'] = facet
        can_use_prepared = (
            not preview and not q and not genres and not platforms and not start and not end
            and (not timeline or category == 'newest') and not status and not min_metacritic and not min_igdb_score
        )
        if can_use_prepared:
            query = await game_browse.filters(service.sources, category=category,genres=genres,platforms=platforms,
                start=start,end=end,q=q,min_metacritic=min_metacritic,min_igdb_score=min_igdb_score,timeline=timeline,
                hide_erotic_games=hide_erotic,status=status,today=today,policy=policy,**options)
            prepared = await game_browse.prepared_page(db, query, limit=limit, cursor=cursor)
            if prepared is not None:
                result = await game_browse.project(
                    db, viewer_id if approved else None, prepared,
                    check_local_visibility=is_local('igdb'), hide_erotic_games=hide_erotic,
                )
                if approved and cursor is None:
                    from core.game_background import observe_browse
                    background.add_task(observe_browse,db.bind,viewer_id,category,result['results'])
                return result
        # Authentication/catalog policy reads must not occupy a pooled connection
        # while a cold public ranking is waiting on providers.
        await db.close()
        query = await game_browse.filters(service.sources, category=category,genres=genres,platforms=platforms,
            start=start,end=end,q=q,min_metacritic=min_metacritic,min_igdb_score=min_igdb_score,timeline=timeline,
            hide_erotic_games=hide_erotic,status=status,today=today,policy=policy,**options)
        if preview:
            return await game_browse.project(db, viewer_id if approved else None,
                                            await browse_preview(db, query, limit))
        page = await service.page(query,limit=limit,cursor=cursor,
            wait_seconds=.15 if min_metacritic else None)
        result=await game_browse.project(db,viewer_id if approved else None,page)
        if approved and cursor is None and not q and not genres and not platforms and not start and not end and not timeline and not status:
            from core.game_background import observe_browse
            background.add_task(observe_browse,db.bind,viewer_id,category,result['results'])
        return result
    except ProviderError as cause:
        code = 409 if cause.code=='cursor_expired' else 422 if cause.code in {'invalid_request','invalid_cursor'} else 503
        message = 'This Games page expired. Refresh the results.' if code==409 else 'Invalid game filters or page.' if code==422 else 'Games are temporarily unavailable.'
        raise HTTPException(code,message) from None


@approved_router.post('/state')
async def batch_state(body: GameStateBatch, db: DB, viewer: Reader) -> list[GameEntryOut]:
    return await tracking.states(db, viewer.id, body.work_ids)


@approved_router.get('/works/{work_id}')
@reader
async def editor_state(work_id: WorkId, db: DB, viewer: Reader) -> GameEntryOut:
    entity = await tracking.work(db, work_id)
    state = (await tracking.states(db, viewer.id, [work_id]))[0]
    if capabilities(entity.attributes).playable_child and state.base_work_id is None:
        state.base_work_id = await tracking.base_work_id(db, entity)
    return state


@approved_router.get('/works/{work_id}/steam-progress')
@reader
async def steam_progress(work_id: WorkId, db: DB, viewer: Writer, response: Response) -> dict:
    from core.game_steam_progress import context
    await tracking.work(db, work_id)
    response.headers['Cache-Control'] = 'private, no-store'
    return await context(db, viewer.id, work_id)


@approved_router.post('/steam-progress/warnings/{field}')
async def acknowledge_steam_warning(field: Literal['playtime', 'achievements'], db: DB, viewer: Writer) -> dict:
    from core.game_steam_progress import acknowledge
    await acknowledge(db, viewer.id, field)
    return {'acknowledged': field}


@router.get('/works/{work_id}/children')
@reader
async def game_children(work_id:WorkId,db:DB,viewer:Viewer,response:Response,
        offset:Annotated[int,Query(ge=0)]=0,limit:Annotated[int,Query(ge=1,le=50)]=24) -> dict:
    from core.game_children import children
    work, approved = await visible_game(db, work_id, viewer, response)
    return await children(db,work_id,viewer.id if approved else None,offset=offset,limit=limit,base=work)


@approved_router.patch('/entries/{work_id}')
async def save_entry(work_id: WorkId, body: GamePatch, db: DB, viewer: Writer,background:BackgroundTasks) -> GameEntryOut:
    result=await tracking.save_entry(db, viewer.id, work_id, body)
    background.add_task(request_game_metadata,work_id,db.bind)
    from core.game_background import observe_work
    background.add_task(observe_work,work_id,db.bind,viewer.id,1)
    return result


@approved_router.delete('/entries/{work_id}')
async def remove_entry(work_id: WorkId, db: DB, viewer: Writer,background:BackgroundTasks,
                       revision: Annotated[int, Query(ge=1)],
                       confirmed: bool = False) -> dict:
    if not confirmed:
        raise HTTPException(409, 'Confirm removal of the base game and its listed expansions')
    await tracking.remove_entry(db, viewer.id, work_id, revision)
    from core.game_background import observe_work
    background.add_task(observe_work,work_id,db.bind,viewer.id,1)
    return {'deleted': True}


@approved_router.patch('/children/{work_id}')
async def save_child(work_id: WorkId, body: ChildPatch, db: DB, viewer: Writer,background:BackgroundTasks,
                     listed: bool = True) -> GameEntryOut:
    result=await tracking.save_child(db, viewer.id, work_id, body, listed=listed)
    from core.game_background import observe_work
    background.add_task(observe_work,work_id,db.bind,viewer.id,1)
    return result


@approved_router.delete('/children/{work_id}')
async def unlist_child(work_id: WorkId, db: DB, viewer: Writer,background:BackgroundTasks,
                       revision: Annotated[int, Query(ge=1)]) -> GameEntryOut:
    await tracking.lock_owner(db, viewer.id)
    await tracking.work(db, work_id)
    row = await db.scalar(select(GameChildState).where(
        GameChildState.user_id == viewer.id, GameChildState.work_id == work_id))
    tracking.require_revision(row, revision)
    if row:
        row.base_entry_id = None
        row.revision += 1
    await db.commit()
    from core.game_background import observe_work
    background.add_task(observe_work,work_id,db.bind,viewer.id,1)
    return (await tracking.states(db, viewer.id, [work_id]))[0]


@approved_router.put('/favorites/order')
async def favorite_order(body: GameFavoriteOrder, db: DB, viewer: Writer) -> dict:
    await tracking.reorder_favorites(db, viewer.id, body.work_ids)
    return {'work_ids': body.work_ids}


@approved_router.put('/favorites/{work_id}')
async def set_favorite(work_id: WorkId, body: FavoritePatch, db: DB, viewer: Writer,background:BackgroundTasks) -> GameEntryOut:
    await tracking.lock_owner(db, viewer.id)
    entity = await tracking.work(db, work_id)
    caps = capabilities(entity.attributes)
    if not caps.independent or body.favorite and caps.game_class == 'port':
        raise HTTPException(422, 'Only independently playable games can be favorites')
    await tracking.set_favorite(db, viewer.id, work_id, body.favorite)
    await db.commit()
    from core.game_background import observe_work
    background.add_task(observe_work,work_id,db.bind,viewer.id,1)
    return (await tracking.states(db, viewer.id, [work_id]))[0]


@router.get('/works/{work_id}/achievements')
@reader
async def achievement_page(work_id: WorkId, db: DB, viewer: Viewer, response: Response,
                            offset: Annotated[int, Query(ge=0)] = 0,
                            limit: Annotated[int, Query(ge=1, le=200)] = 50,
                            include_store: bool = False,
                            sort: Literal['default', 'global'] = 'default',
                            grouped: bool | None = None) -> AchievementPage:
    work, approved = await visible_game(db, work_id, viewer, response)
    from core.game_edition_sources import steam_store
    from core.game_ratings import app_id
    owner,app=await steam_store(db,work) if include_store or not approved else (work,await app_id(db,work))
    catalogue=None
    if include_store and offset==0 and capabilities(work.attributes).independent:
        from core.game_achievements import stored_catalogue, view as achievement_catalogue
        if approved:
            # A ready status must describe rows read after that refresh finished.
            catalogue=await achievement_catalogue(db,work,store=(owner,app),enqueue=bool(app))
        else:
            catalogue=stored_catalogue(work,owner,app)
    filters = (GameAchievement.work_id == owner.id, GameAchievement.active.is_(True), GameAchievement.app_id == app)
    if approved:
        query = select(GameAchievement, GameAchievementUnlock.achievement_id).outerjoin(
            GameAchievementUnlock, (GameAchievementUnlock.achievement_id == GameAchievement.id)
            & (GameAchievementUnlock.user_id == viewer.id) & (GameAchievementUnlock.work_id == work.id))
    else:
        query = select(GameAchievement, literal(None))
    listed = await db.scalar(select(GameEntry.work_id).where(
        GameEntry.user_id==viewer.id, GameEntry.work_id==work_id)) if approved and sort == 'default' and grouped is None else None
    flags = None
    if approved and app and include_store and (sort == 'global' or grouped is not None):
        from core.steam_cache import player_achievement_flags
        flags = await db.scalar(select(player_achievement_flags(viewer.id, app)))
    position = func.coalesce(GameAchievement.group_order, 0)
    counts = (await db.execute(select(position, func.min(GameAchievement.group_id),
        func.min(GameAchievement.group_name), func.count()).where(*filters)
        .group_by(position).order_by(position))).all()
    total = sum(row[3] for row in counts)
    groups = []
    if any(rank > 0 for rank, *_ in counts):
        groups = [dict(id=key if rank else 'base', name=name if rank else 'Base Game', order=rank, total=size)
                  for rank, key, name, size in counts]
    # Preserve the editor's schema ordering when it omits the view parameter.
    order = [GameAchievement.sort_order.asc().nulls_last() if listed is not None
             else GameAchievement.global_percentage.desc().nulls_last(), GameAchievement.id]
    if grouped and groups:
        order.insert(0, position)
    rows = (await db.execute(query.where(*filters).order_by(*order).offset(offset).limit(limit))).all()
    from core.game_achievement_source import icon
    results = []
    for row, unlocked in rows:
        observations = [profile[row.api_name] for profile in flags or () if row.api_name in profile]
        results.append(AchievementOut.model_validate(row).model_copy(update={
            'icon_url': icon(row.icon_url, row.app_id), 'locked_icon_url': icon(row.locked_icon_url, row.app_id),
            **({'group_id': 'base', 'group_name': 'Base Game', 'group_order': 0}
               if groups and not row.group_order else {}),
            'unlocked': unlocked is not None, 'steam_unlocked': any(observations) if observations else None,
        }))
    result = AchievementPage(results=results, total=total, offset=offset, limit=limit,
                             steam_app_id=app, achievement_catalogue=catalogue, has_groups=bool(groups), groups=groups)
    if approved and catalogue and app:
        await db.commit()
    return result


@approved_router.get('/works/{work_id}/achievement-catalogue')
@reader
async def achievement_catalogue(work_id:WorkId,db:DB,viewer:Reader,include_store:bool=False) -> dict:
    from core.game_achievements import view
    result=await view(db,await tracking.work(db,work_id),enqueue=True,include_store=include_store)
    await db.commit()
    return result


@approved_router.get('/users/{username}/index')
@reader
async def game_list_index(username: str, db: DB, viewer: Viewer, response: Response, background_tasks: BackgroundTasks,
    limit: Annotated[int, Query(ge=1, le=10000)] = 10000) -> GameListIndexOut:
    user, _ = await profile_access(db, username, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    rows = await profile_list_read_model.game_members(db, background_tasks, user.id)
    if rows is None:
        rows = await game_profile_list.index_rows(db, user.id, limit)
    complete = rows is not None and len(rows) <= limit
    return GameListIndexOut(complete=complete, results=rows if complete else [],
        category_presentation=await list_categories.read(db, user.id))


@approved_router.get('/users/{username}/rows')
@reader
async def game_list_rows(username: str, db: DB, viewer: Viewer, response: Response,
    ids: Annotated[list[Annotated[int, Field(gt=0, le=2147483647)]], Query(min_length=1, max_length=100)]) -> list[GameEntryOut]:
    user, owner = await profile_access(db, username, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    members = game_profile_list.memberships(user.id)
    allowed = set(await db.scalars(select(members.c.work_id).where(members.c.work_id.in_(ids))))
    rows = {row.subject.catalogue_id:row for row in await tracking.states(db,user.id,allowed,owner=owner)}
    return [rows[id] for id in dict.fromkeys(ids) if id in rows]


@approved_router.get('/users/{username}/list')
@reader
async def user_list(username: str, db: DB, viewer: Viewer, response: Response, background_tasks: BackgroundTasks,
                    status: GameStatus | None = None,
                    sort: Literal['title', 'score', 'progress', 'updated'] = 'title',
                    q: Annotated[str, Query(max_length=200)] = '',
                    genre: Annotated[str, Query(max_length=200)] = '',
                    year: Annotated[str | None, Query(pattern=r'^\d{4}$')] = None,
                    favorites: bool = False,
                    complete: bool = False,
                    grouped: bool = False,
                    include_resident_list: bool = False,
                    offset: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=200)] = 50) -> GameListOut:
    if not complete:
        from core import game_profile_window
        response.headers['Cache-Control'] = 'private, no-store'
        return await game_profile_window.window(db, username, viewer, status=status, sort=sort, q=q,
            genre=genre, year=year, favorites=favorites, grouped=grouped, offset=offset, limit=limit,
            include_resident_list=include_resident_list)
    user, owner = await profile_access(db, username, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    window = dict(status=status, sort=sort, genre=genre, year=year, favorites=favorites,
        complete=complete, grouped=grouped, offset=offset, limit=limit)
    # Text search keeps the catalogue's PostgreSQL collation and literal matching rules.
    members = await profile_list_read_model.game_members(db, background_tasks, user.id) if not q.strip() else None
    if members is None:
        ids, summary = await game_profile_list.live_page(db, user.id, q=q, **window)
    else:
        ids, summary = await game_profile_list.prepared_page(db, user.id, members, **window)
    rows = {r.subject.catalogue_id: r for r in await tracking.states(db, user.id, ids, owner=owner)}
    return GameListOut(**summary, results=[rows[i] for i in ids if i in rows],
        profile=GameListProfile.model_validate(await profile_header(db, user, owner, viewer)))


@approved_router.get('/users/{username}/compare')
@reader
async def compare_games(username: str, db: DB, viewer: Viewer, response: Response,
                        background_tasks: BackgroundTasks, show_all: bool = False,
                        sort: Literal['target', 'viewer'] = 'target', status: str | None = None,
                        q: str = '', genre: str = '', year: str | None = None,
                        favorites: bool = False):
    """Return compact score rows for an inline profile comparison."""
    from core import game_profile_window

    response.headers['Cache-Control'] = 'private, no-store'
    target, owner = await profile_access(db, username, viewer)
    if owner:
        raise HTTPException(400, 'A profile cannot be compared with itself')
    target_page = await game_profile_window.window(db, username, viewer, status=None, sort='title', q='', genre='',
        year=None, favorites=False, grouped=False, offset=0, limit=10000)
    viewer_page = await game_profile_window.window(db, viewer.username, viewer, status=None, sort='title', q='', genre='',
        year=None, favorites=False, grouped=False, offset=0, limit=10000)

    def compact(row, score):
        data = row.model_dump(mode='json') if hasattr(row, 'model_dump') else dict(row)
        subject = data.get('subject') or {}
        return {'id': subject.get('catalogue_id'), 'title': data.get('title', ''), 'type': 'game',
                'status': data.get('status'), 'score': score, 'compare_score': None,
                'year': data.get('year'), 'image_url': data.get('image_url'),
                'total_seconds': data.get('total_seconds'), 'genres': data.get('genres', []),
                'favorite': bool(data.get('favorite')), 'base_work_id': data.get('base_work_id')}

    def matches(row):
        return ((not status or row.status == status) and
                (not q.strip() or q.strip().casefold() in str(row.title or '').casefold()) and
                (not genre or genre in (row.genres or [])) and
                (not year or row.year == year) and
                (not favorites or row.favorite is True))
    target_map = {row.subject.catalogue_id: row for row in target_page.results if matches(row)}
    viewer_map = {row.subject.catalogue_id: row for row in viewer_page.results if matches(row)}
    shared = [identifier for identifier, row in target_map.items()
              if row.score is not None and viewer_map.get(identifier) is not None and viewer_map[identifier].score is not None]
    identifiers = list(dict.fromkeys((list(target_map) + list(viewer_map)) if show_all else shared))
    rows = []
    for identifier in identifiers:
        target_row, viewer_row = target_map.get(identifier), viewer_map.get(identifier)
        base = target_row or viewer_row
        row = compact(base, target_row.score if target_row else None)
        row['compare_score'] = viewer_row.score if viewer_row else None
        rows.append(row)
    score = (lambda row: row['score'] if sort == 'target' else row['compare_score'])
    rows.sort(key=lambda row: (score(row) is None, -(score(row) or 0), str(row.get('title') or '').lower(), row['id']))
    viewer_profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == viewer.id))
    return {'results': rows, 'total': len(rows), 'profile': target_page.profile.model_dump(mode='json'),
            'viewer_profile_color': viewer_profile.profile_color if viewer_profile else '#3db4f2',
            'group_counts': {}, 'status_counts': {}}


@approved_router.get('/users/{username}/favorites')
@reader
async def favorites(username: str, db: DB, viewer: Viewer,
                    offset: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=200)] = 50) -> GameListOut:
    user, owner = await profile_access(db, username, viewer)
    query = select(GameFavorite.work_id).where(GameFavorite.user_id == user.id)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    ids = list((await db.scalars(query.order_by(GameFavorite.position.asc().nullslast(), GameFavorite.work_id)
        .offset(offset).limit(limit))).all())
    # Favorite cards need no private editor notes or revision. Fetch the full
    # viewer-scoped editor state on interaction rather than copying every note.
    rows = {row.subject.catalogue_id: row for row in await tracking.states(db, user.id, ids, owner=False)}
    return GameListOut(results=[rows[identifier] for identifier in ids], total=total, offset=offset, limit=limit,
        profile=GameListProfile.model_validate(await profile_header(db, user, owner, viewer)))


@approved_router.get('/playing')
@reader
async def playing_games(db: DB, viewer: Reader,
                       limit: Annotated[int, Query(ge=1, le=50)] = 12) -> GamePlayingOut:
    # Dashboard is a small, focused main-game shelf; the complete Games list
    # remains the source for all statuses and separately listed expansions.
    query = select(GameEntry.work_id).where(GameEntry.user_id == viewer.id, GameEntry.status == 'playing')
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    ids = list((await db.scalars(query.order_by(GameEntry.updated_at.desc(), GameEntry.work_id).limit(limit))).all())
    states = {state.subject.catalogue_id: state for state in await tracking.states(db, viewer.id, ids)}
    return GamePlayingOut(results=[states[identifier] for identifier in ids], total=total)


@approved_router.get('/activity')
@reader
async def following_activity(db: DB, viewer: Reader) -> dict:
    from core import game_activity
    return {'results': await game_activity.rows(db, game_activity.following_ids(viewer.id), public_only=True)}


@approved_router.get('/users/{username}/activity')
@reader
async def profile_activity(username: str, db: DB, viewer: Viewer,
                           limit: Annotated[int, Query(ge=1, le=60)] = 12) -> dict:
    from core import activity_feed, game_activity
    user, _ = await profile_access(db, username, viewer)
    cards, _ = await activity_feed.read(db, viewer_id=viewer.id, owner_id=user.id,
                                        screen=False, games=True, limit=limit)
    if cards is not None:
        return {'results': cards}
    return {'results': await game_activity.rows(db, [user.id], limit=limit)}


@approved_router.get('/works/{work_id}/social')
@reader
async def game_social(work_id: WorkId, db: DB, viewer: Reader) -> dict:
    from core import activity_feed, game_activity
    work=await tracking.work(db, work_id)
    people = await game_activity.social_people(db, viewer.id, work_id)
    activities = following = None
    title = ('game', work_id)
    activities, _ = await activity_feed.read(db, viewer_id=viewer.id, owner_id=viewer.id,
                                             screen=False, games=True, title=title, limit=30)
    following, _ = await activity_feed.read(db, viewer_id=viewer.id,
                                            screen=False, games=True, title=title, limit=30)
    if activities is None:
        activities = await game_activity.rows(db, [viewer.id], limit=30, work_id=work_id)
    if following is None:
        following = await game_activity.rows(db, game_activity.following_ids(viewer.id),
                                              limit=30, work_id=work_id, public_only=True)
    return {'people': people, 'game_class': capabilities(work.attributes).game_class,
            'activities': activities, 'following_activities': following}


router.include_router(approved_router)

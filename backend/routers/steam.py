"""Steam connections share account ownership and sync jobs, with a dedicated review."""
from typing import Annotated, Literal
from datetime import date
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, func, true, column
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from core import game_tracking, steam_sync, steam_cache, steam_targets
from core.account_sync import require_idle_account
from core.game_access import approved_games_viewer
from core.import_admission import require_import_slot
from core.steam import SteamError, SteamSource
from db import AsyncSessionLocal, get_db
from dependencies import get_current_user
from models import CollectionSource, MediaServerConnection, SteamConnection, SyncJob, SyncStatus, User

router = APIRouter(prefix='/connections/steam', tags=['steam'], dependencies=[Depends(approved_games_viewer)])
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]
Viewer = Annotated[User, Depends(get_current_user)]


class Options(BaseModel):
    sync_achievements: bool = True
    sync_playtime: bool = True
    sync_wishlist: bool = False
    auto_add_games: bool = False
    timezone: str = Field(default='UTC', max_length=80)

    @field_validator('timezone')
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('Choose a valid timezone') from None
        return value


class Connect(Options):
    profile: str = Field(min_length=1, max_length=300)


class Draft(BaseModel):
    wishlist_overrides: dict[str, bool] = Field(default_factory=dict, max_length=100000)
    ratings: dict[str, Annotated[float, Field(ge=0, le=10, allow_inf_nan=False)] | None] = Field(default_factory=dict, max_length=100000)
    statuses: dict[str, Literal['completed', 'playing', 'played', 'planning', 'paused', 'dropped']] = Field(default_factory=dict, max_length=100000)
    start_dates: dict[str, date | None] = Field(default_factory=dict, max_length=100000)
    import_status: Literal['completed', 'playing', 'played', 'planning', 'paused', 'dropped'] = 'completed'
    completion_dates: dict[str, date | None] = Field(default_factory=dict, max_length=100000)
    generation: int = Field(ge=1)
    minimum_playtime: int = Field(default=30, ge=0, le=10000000)
    minimum_achievements: int = Field(default=1, ge=0, le=50000)

    @field_validator('ratings')
    @classmethod
    def valid_ratings(cls, value):
        from core.tracking_rules import normalize_score
        return {key: normalize_score(score, 0.1) for key, score in value.items()}
    playtime_enabled: bool = True
    achievements_enabled: bool = True
    overrides: dict[str, bool] = Field(default_factory=dict, max_length=100000)
    sort: str = Field(default='playtime', pattern='^(playtime|alphabetical|completion)$')


class MetadataBatch(BaseModel):
    apps: list[Annotated[str, Field(pattern=r'^[1-9][0-9]{0,9}$')]] = Field(min_length=1, max_length=8)


class ProgressBatch(MetadataBatch):
    generation: int = Field(ge=1)


class ImportSelection(Draft):
    selected_wishlist: list[str] | None = Field(default=None, max_length=100000)
    selected_apps: list[str] | None = Field(default=None, max_length=100000)


@router.post('/metadata')
async def metadata(body: MetadataBatch, viewer: Viewer, db: DB) -> dict:
    from core.catalogue_providers import ProviderError
    source = SteamSource(AsyncSessionLocal)
    cached = await steam_cache.public_metadata(db, body.apps)
    async def one(app):
        prior = cached.get(app, {})
        checked = prior.get('release_checked_at')
        if prior.get('release_date') or checked and datetime.fromisoformat(checked) > steam_sync.now() - timedelta(days=30):
            return app, {'release_date': prior.get('release_date')}
        try:
            value = await source.metadata(app)
            await steam_cache.save_public(AsyncSessionLocal, [{'app_id': app, **value}], release_checked=True)
            return app, value
        except (ProviderError, SteamError):
            return app, {'release_date': None}
    return dict(await asyncio.gather(*(one(app) for app in dict.fromkeys(body.apps))))


def selected_games(library, draft):
    from core.steam_companions import is_excluded
    return [row['app_id'] for row in library if not is_excluded(row['app_id']) and draft.overrides.get(row['app_id'],
        (draft.playtime_enabled and row['playtime_minutes'] >= draft.minimum_playtime)
        or (draft.achievements_enabled and row.get('achievement_count') is not None
            and row['achievement_count'] >= draft.minimum_achievements))]


async def owned(db, user_id, connection_id, *, lock=False):
    statement = select(SteamConnection).where(SteamConnection.connection_id == connection_id, SteamConnection.user_id == user_id)
    state = await db.scalar(statement.with_for_update().execution_options(populate_existing=True) if lock else statement)
    if not state:
        raise HTTPException(404, 'Steam connection not found')
    return state


@router.post('/{connection_id}/background')
async def background_details(connection_id: int, background: BackgroundTasks, db: DB, viewer: Viewer) -> dict:
    state = await owned(db, viewer.id, connection_id, lock=True)
    if state.imported:
        raise HTTPException(409, 'This library has already been imported.')
    job = await queue_details(db, state, background, len(state.library))
    await db.commit()
    return {'job_id': job.id}


async def queue_details(db, state, background, total):
    # Both callers hold the connection lock, so the review and early import join one job.
    job = await db.scalar(select(SyncJob).where(SyncJob.connection_id == state.connection_id,
        SyncJob.user_id == state.user_id, SyncJob.job_type == 'steam_details',
        SyncJob.stats['generation'].as_integer() == state.generation,
        SyncJob.status.in_((SyncStatus.pending, SyncStatus.running))).order_by(SyncJob.id.desc()).limit(1))
    if job is None:
        job = SyncJob(user_id=state.user_id, connection_id=state.connection_id, source=CollectionSource.steam,
            job_type='steam_details', status=SyncStatus.pending, total_items=total, stats={'generation': state.generation})
        db.add(job); await db.flush()
        background.add_task(steam_sync.background_details, AsyncSessionLocal, state.user_id, state.connection_id, job.id)
    return job


@router.get('/{connection_id}/achievement-progress')
async def detail_progress(connection_id: int, db: DB, viewer: Viewer) -> dict:
    state = await owned(db, viewer.id, connection_id)
    job = await latest_job(db, viewer.id, connection_id)
    states = await steam_targets.import_states(db, state.library, user_id=viewer.id,
        settled=bool(job and job.status in (SyncStatus.completed, SyncStatus.failed, SyncStatus.cancelled)))
    visible = [game for game in state.library if states[game['app_id']] not in ('listed', 'software')]
    games = await steam_cache.read_progress(db, viewer.id, state.steam_id, visible)
    from core.steam_wishlist import present as wishlist_view
    wishlist = await wishlist_view(db, state.wishlist or [], user_id=viewer.id,
        settled=bool(job and job.status in (SyncStatus.completed, SyncStatus.failed, SyncStatus.cancelled)))
    patches = [{**{key: value for key, value in game.items() if key == 'app_id' or key.startswith('achievement_')},
                'mapping_state': states[game['app_id']]} for game in games]
    patches.extend({'app_id': app, 'mapping_state': mapping} for app, mapping in states.items() if mapping in ('listed', 'software'))
    return {'wishlist': wishlist, 'games': patches}


async def latest_job(db, user_id, connection_id):
    return await db.scalar(select(SyncJob).where(SyncJob.user_id == user_id, SyncJob.connection_id == connection_id,
        SyncJob.job_type == 'steam_prepare').order_by(SyncJob.id.desc()).limit(1))


def summary(state):
    return {'id': state.connection_id, 'steam_id': state.steam_id, 'imported': state.imported,
            'sync_achievements': state.sync_achievements, 'sync_playtime': state.sync_playtime,
            'auto_add_games': state.auto_add_games, 'sync_wishlist': state.sync_wishlist, 'timezone': state.timezone,
            'selected_count': len(state.selection), 'generation': state.generation}


async def queue_preparation(db, state, background):
    job = SyncJob(user_id=state.user_id, source=CollectionSource.steam, connection_id=state.connection_id,
                  job_type='steam_prepare', status=SyncStatus.pending, total_items=len(state.library), current_step='Loading Steam library')
    db.add(job)
    await db.commit()
    background.add_task(steam_sync.preparation, AsyncSessionLocal, state.user_id, state.connection_id, job.id)
    return job


@router.get('')
async def connections(db: DB, viewer: Viewer) -> list[dict]:
    return [summary(state) for state in await db.scalars(select(SteamConnection).where(SteamConnection.user_id == viewer.id))]


@router.post('', status_code=201)
async def connect(body: Connect, background: BackgroundTasks, db: DB, viewer: Viewer) -> dict:
    source = SteamSource(AsyncSessionLocal)
    try:
        profile = await source.profile(body.profile)
        from core.steam_companions import fold_library
        library = fold_library(await source.library(profile['steam_id']))
    except SteamError as error:
        raise HTTPException(422, str(error)) from None
    try:
        wishlist = await source.wishlist(profile['steam_id'])
        wishlist_error = None
    except SteamError as error:
        wishlist, wishlist_error = None, str(error)
    await require_import_slot(db, viewer.id)
    await require_idle_account(db, viewer.id)
    existing = await db.scalar(select(SteamConnection).where(SteamConnection.user_id == viewer.id,
                                                           SteamConnection.steam_id == profile['steam_id']))
    if existing:
        return summary(existing)
    conn = MediaServerConnection(user_id=viewer.id, type='steam', name=profile['name'],
        url=f"https://steamcommunity.com/profiles/{profile['steam_id']}", token='',
        provider_account_id=profile['steam_id'], libraries_confirmed=False,
        sync_collection=False, sync_watched=False, sync_ratings=False, sync_playback=False)
    db.add(conn)
    await db.flush()
    state = SteamConnection(connection_id=conn.id, user_id=viewer.id, steam_id=profile['steam_id'],
        library=await steam_sync.attach_dates(db, library), sync_achievements=body.sync_achievements, sync_playtime=body.sync_playtime,
        auto_add_games=body.auto_add_games, timezone=body.timezone, sync_wishlist=body.sync_wishlist,
        wishlist=wishlist, wishlist_state={'error': wishlist_error} if wishlist_error else {})
    db.add(state)
    await db.flush()
    await queue_preparation(db, state, background)
    return summary(state)


@router.get('/{connection_id}')
async def review(connection_id: int, db: DB, viewer: Viewer) -> dict:
    state = await owned(db, viewer.id, connection_id)
    job = await latest_job(db, viewer.id, connection_id)
    states = await steam_targets.import_states(db, state.library, user_id=viewer.id,
        settled=bool(job and job.status in (SyncStatus.completed, SyncStatus.failed, SyncStatus.cancelled)))
    visible = [game for game in state.library if states[game['app_id']] not in ('listed', 'software')]
    progress = await steam_cache.read_progress(db, viewer.id, state.steam_id, visible)
    library = [{**game, 'mapping_state': states[game['app_id']]} for game in progress]
    from core.steam_wishlist import present as wishlist_view
    wishlist = await wishlist_view(db, state.wishlist or [], user_id=viewer.id,
        settled=bool(job and job.status in (SyncStatus.completed, SyncStatus.failed, SyncStatus.cancelled)))
    return {**summary(state), 'library': library, 'library_ready': bool(state.library), 'draft': state.draft,
        'wishlist': wishlist, 'wishlist_error': (state.wishlist_state or {}).get('error'),
        'job': {'status': job.status.value, 'current': job.processed_items, 'total': job.total_items,
                'error': job.error_message, 'warnings': job.warnings or []} if job else None}


@router.patch('/{connection_id}')
async def options(connection_id: int, body: Options, db: DB, viewer: Viewer) -> dict:
    await require_idle_account(db, viewer.id)
    state = await owned(db, viewer.id, connection_id, lock=True)
    if body.sync_playtime and not state.sync_playtime:
        # Start a new baseline on re-enable; never add the disabled interval twice.
        state.checkpoints = {app: {k: v for k, v in value.items() if k != 'playtime_minutes'} for app, value in state.checkpoints.items()}
    state.sync_achievements, state.sync_playtime = body.sync_achievements, body.sync_playtime
    state.auto_add_games, state.timezone = body.auto_add_games, body.timezone
    state.sync_wishlist = body.sync_wishlist
    state.generation += 1
    await db.commit()
    return summary(state)


@router.post('/{connection_id}/achievements')
async def achievements(connection_id: int, body: ProgressBatch, db: DB, viewer: Viewer) -> dict:
    header = (await db.execute(select(SteamConnection.steam_id, SteamConnection.generation, SteamConnection.imported).where(
        SteamConnection.connection_id == connection_id, SteamConnection.user_id == viewer.id))).one_or_none()
    if header is None:
        raise HTTPException(404, 'Steam connection not found')
    if header.generation != body.generation or header.imported:
        raise HTTPException(409, 'Steam import changed. Reload to continue.')
    elements = func.jsonb_array_elements(SteamConnection.library).table_valued(column('value', JSONB)).alias('games')
    games = list(await db.scalars(select(elements.c.value).select_from(SteamConnection).join(elements, true()).where(
        SteamConnection.connection_id == connection_id, SteamConnection.user_id == viewer.id,
        elements.c.value['app_id'].astext.in_(set(body.apps)))))
    if {game['app_id'] for game in games} != set(body.apps):
        raise HTTPException(422, 'Games must belong to this Steam library')
    values, requests = await steam_cache.load_progress(AsyncSessionLocal, viewer.id, header.steam_id, games, SteamSource(AsyncSessionLocal))
    job = await latest_job(db, viewer.id, connection_id)
    states = await steam_targets.import_states(db, games, user_id=viewer.id,
        settled=bool(job and job.status in (SyncStatus.completed, SyncStatus.failed, SyncStatus.cancelled)))
    return {'games': [{**value, 'mapping_state': states[value['app_id']]} for value in values], 'provider_requests': requests}


@router.post('/{connection_id}/retry')
async def retry(connection_id: int, background: BackgroundTasks, db: DB, viewer: Viewer) -> dict:
    state = await owned(db, viewer.id, connection_id)
    if state.imported:
        raise HTTPException(409, 'This library has already been imported.')
    # Network I/O stays outside owner/state locks.
    native, generation = state.steam_id, state.generation
    try:
        from core.steam_companions import fold_library
        library = fold_library(await SteamSource(AsyncSessionLocal).library(native))
    except SteamError as error:
        raise HTTPException(422, str(error)) from None
    await require_import_slot(db, viewer.id, connection_id=connection_id)
    state = await owned(db, viewer.id, connection_id, lock=True)
    if state.generation != generation:
        raise HTTPException(409, 'Steam connection changed. Reload to continue.')
    job = await latest_job(db, viewer.id, connection_id)
    if job and job.status in (SyncStatus.pending, SyncStatus.running):
        raise HTTPException(409, 'Steam library is already loading.')
    state.generation += 1
    previous = {row['app_id']: row for row in state.library}
    for row in library:
        old = previous.get(row['app_id'], {})
        if old.get('playtime_minutes') == row['playtime_minutes'] and old.get('achievement_checked_at'):
            row.update({key: old[key] for key in ('achievement_count', 'achievement_total', 'achievement_checked_at')})
    state.library = await steam_sync.attach_dates(db, library)
    await queue_preparation(db, state, background)
    return summary(state)


async def validate_draft(db, viewer, connection_id, body):
    from core.steam_companions import is_excluded
    await game_tracking.lock_owner(db, viewer.id)
    state = await owned(db, viewer.id, connection_id, lock=True)
    if state.imported or state.generation != body.generation:
        raise HTTPException(409, 'Steam import changed. Reload to continue.')
    apps = {row['app_id'] for row in state.library}
    if any(is_excluded(app) for app in body.overrides):
        raise HTTPException(422, 'tModLoader is folded into Terraria and cannot be imported separately.')
    if (body.overrides.keys() | body.statuses.keys() | body.start_dates.keys() | body.completion_dates.keys() | body.ratings.keys()) - apps:
        raise HTTPException(422, 'Selection contains games outside this Steam library.')
    if body.wishlist_overrides.keys() - {row['app_id'] for row in state.wishlist or []}:
        raise HTTPException(422, 'Selection contains games outside this Steam wishlist.')
    return state


@router.put('/{connection_id}/draft')
async def save_draft(connection_id: int, body: Draft, db: DB, viewer: Viewer) -> dict:
    state = await validate_draft(db, viewer, connection_id, body)
    state.draft = body.model_dump(mode='json', exclude={'generation'})
    selection = selected_games(state.library, body)
    listed = await steam_targets.listed_apps(db, viewer.id, selection)
    await db.commit()
    return {'selected_count': len(selection) - len(listed)}


@router.post('/{connection_id}/import')
async def commit_import(connection_id: int, body: ImportSelection, background: BackgroundTasks, db: DB, viewer: Viewer) -> dict:
    await require_idle_account(db, viewer.id)
    state = await validate_draft(db, viewer, connection_id, body)
    library = list(state.library)
    if body.selected_apps is None:
        selection = selected_games(await steam_cache.read_progress(db, viewer.id, state.steam_id, library), body)
    else:
        selection = list(dict.fromkeys(body.selected_apps))
    if set(selection) - {row['app_id'] for row in library}:
        raise HTTPException(422, 'Selection contains games outside this Steam library.')
    # Finish pending identity checks outside all owner/connection locks. Cached
    # exact references and known Steam IDs make this a cheap no-op when ready.
    wishlist_ids = ({row['app_id'] for row in state.wishlist or []
        if body.wishlist_overrides.get(row['app_id'], state.sync_wishlist)}
        if body.selected_wishlist is None else set(body.selected_wishlist))
    if wishlist_ids - {row['app_id'] for row in state.wishlist or []}:
        raise HTTPException(422, 'Selection contains games outside this Steam wishlist.')
    wishlist = list(state.wishlist or [])
    selected_ids = set(selection)
    selected_library = [game for game in library if game['app_id'] in selected_ids]
    job = await latest_job(db, viewer.id, connection_id)
    # If the viewer finishes early, the pending identity checks can reveal
    # additional existing entries even outside the manual selection.
    if job and job.status in (SyncStatus.pending, SyncStatus.running):
        selected_library = library
    await db.commit()
    from core.steam_targets import classify
    try:
        await classify(AsyncSessionLocal, [*selected_library, *(game for game in wishlist if game['app_id'] in wishlist_ids)])
    except SteamError as error:
        raise HTTPException(409, str(error)) from None
    await require_idle_account(db, viewer.id)
    state = await validate_draft(db, viewer, connection_id, body)
    if list(state.wishlist or []) != wishlist:
        raise HTTPException(409, 'Steam wishlist changed. Reload to continue.')
    library = await steam_cache.read_progress(db, viewer.id, state.steam_id, state.library)
    library = await steam_sync.attach_dates(db, library)
    existing = await steam_targets.listed_apps(db, viewer.id, [game['app_id'] for game in library])
    linked = [*selection, *sorted(existing - selected_ids)]
    created = set()
    await steam_sync.apply_games(db, state, library, linked, initial=True, progress_only=existing, created_works=created,
        initial_status=body.import_status, statuses=body.statuses, ratings=body.ratings,
        completion_dates=body.completion_dates, start_dates=body.start_dates)
    from core.steam_wishlist import apply as apply_wishlist
    wishlist_result = await apply_wishlist(db, state, wishlist, library, selected=wishlist_ids)
    accepted = [app for app in linked if app in state.checkpoints]
    state.selection, state.imported, state.draft = accepted, True, {}
    state.known_apps = sorted(row['app_id'] for row in library)
    # The large review payload is temporary. Recurring sync needs only IDs/checkpoints.
    state.library = []
    state.wishlist = None
    conn = await db.get(MediaServerConnection, connection_id)
    conn.libraries_confirmed = True
    from core.steam_artwork import refresh as refresh_artwork
    background.add_task(refresh_artwork, AsyncSessionLocal, library)
    if state.sync_achievements and accepted:
        accepted_ids = set(accepted)
        if any(game['app_id'] in accepted_ids and steam_sync.progress_pending(game) for game in library):
            await queue_details(db, state, background, len(accepted))
    await db.commit()
    skipped = len(selected_ids - existing - state.checkpoints.keys())
    return {'imported': len(created) + wishlist_result['wishlist_added'],
        **(wishlist_result if wishlist else {}), 'selected': sum(app not in existing for app in accepted),
        **({'skipped': skipped} if skipped else {})}


@router.post('/{connection_id}/wishlist')
async def retry_wishlist(connection_id: int, db: DB, viewer: Viewer) -> dict:
    state = await owned(db, viewer.id, connection_id)
    if state.imported:
        raise HTTPException(409, 'This library has already been imported.')
    native, generation = state.steam_id, state.generation
    await db.close()
    try:
        games = await SteamSource(AsyncSessionLocal).wishlist(native)
        from core.steam_targets import classify
        await classify(AsyncSessionLocal, games)
    except SteamError as error:
        raise HTTPException(422, str(error)) from None
    await game_tracking.lock_owner(db, viewer.id)
    state = await owned(db, viewer.id, connection_id, lock=True)
    if state.imported or state.generation != generation:
        raise HTTPException(409, 'Steam import changed. Reload to continue.')
    state.wishlist = games
    state.wishlist_state = {key:value for key,value in (state.wishlist_state or {}).items() if key != 'error'}
    await db.commit()
    from core.steam_wishlist import present
    return {'wishlist': await present(db, games, settled=True, user_id=viewer.id), 'wishlist_error': None}

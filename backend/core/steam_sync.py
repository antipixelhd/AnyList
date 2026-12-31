"""Steam review and incremental account sync with durable source checkpoints."""
import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from core import catalogue, game_activity, game_tracking, steam_cache
from core.game_access import allowed
from core.game_time import round_game_seconds
from core.game_types import capabilities
from core.steam import SteamError, SteamSource
from core.sync_jobs import SyncCancelled, mark_job_running_unless_cancelled, raise_if_cancelled
from models import SteamConnection, SyncJob, SyncStatus, User
from models.catalogue import CatalogueEntity, MetadataSnapshot
from models.games import GameEntry


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def verified_import_native(evidence):
    if not isinstance(evidence, dict) or evidence.get('version') != 1 or evidence.get('state') != 'bound':
        return None
    try:
        checked = datetime.fromisoformat(evidence.get('checked_at', ''))
        recent = now() - timedelta(days=30) <= checked <= now()
    except (ValueError, TypeError):
        return None
    candidate = str(evidence.get('igdb_id') or '')
    return candidate if recent and candidate.isdecimal() and 0 < int(candidate) <= 2147483647 else None


def progress_pending(game):
    return game['achievement_refresh_due'] or game.get('achievement_refreshing')


def imported_progress_games(state, apps):
    # Older imported checkpoints only persisted the high-water
    # ``playtime_minutes`` field. Keep those apps in the server-owned
    # achievement worker so selecting an import never disables future reads.
    return [{'app_id': app, 'playtime_minutes': checkpoint.get('observed_playtime_minutes', checkpoint.get('playtime_minutes')),
             'last_played': checkpoint.get('last_played')}
            for app in apps if (checkpoint := state.checkpoints.get(app))
            and checkpoint.get('observed_playtime_minutes', checkpoint.get('playtime_minutes')) is not None]


async def background_details(factory, user_id, connection_id, job_id):
    """Owned by the server, so dismissing or leaving the picker cannot stop it."""
    async with factory() as db:
        if not await mark_job_running_unless_cancelled(db, job_id):
            return
        state = await db.get(SteamConnection, connection_id)
        job = await db.get(SyncJob, job_id)
        if job is None or job.status != SyncStatus.running:
            return
        if (state is None or state.user_id != user_id or not allowed(await db.get(User, user_id))
                or (job.stats or {}).get('generation', state.generation) != state.generation):
            job.status = SyncStatus.cancelled
            await db.commit()
            return
        native, generation = state.steam_id, state.generation
        if state.imported:
            library = imported_progress_games(state, state.selection) if state.sync_achievements else []
        else:
            library = list(state.library)
    try:
        from core.game_work import Priority, work_context
        source = SteamSource(factory)
        async with factory() as db:
            library = await attach_dates(db, library)
        library = [game for game in library if game.get('steam_app_type') != 'software']
        library.sort(key=lambda game: -game['playtime_minutes'])
        while library:
            async with factory() as db:
                observed = await steam_cache.read_progress(db, user_id, native, library)
            pending = [game for game in observed if progress_pending(game)]
            if not pending:
                break
            requests = 0
            while pending:
                async with factory() as db:
                    job = await running_job(db, job_id)
                    state = await db.get(SteamConnection, connection_id)
                    if not state or state.generation != generation:
                        job.status = SyncStatus.cancelled
                        await db.commit()
                        return
                    if state.imported:
                        # A regular sync may have published a newer library observation.
                        library = imported_progress_games(state, state.selection) if state.sync_achievements else []
                        current = {game['app_id']: game for game in library}
                        pending = [current[game['app_id']] for game in pending if game['app_id'] in current]
                    batch, pending = pending[:4], pending[4:]
                    job.total_items = len(library)
                    job.processed_items = len(library) - len(pending) - len(batch)
                    await db.commit()
                if batch:
                    with work_context(Priority.CONNECTION, f'user:{user_id}', replace=True):
                        _, claimed = await steam_cache.load_progress(factory, user_id, native, batch, source, read_back=False)
                    requests += claimed
            if not requests:
                await asyncio.sleep(1.5)
        async with factory() as db:
            await game_tracking.lock_owner(db, user_id)
            state = await db.get(SteamConnection, connection_id, with_for_update=True)
            job = await running_job(db, job_id)
            if state and state.generation == generation and state.imported and state.sync_achievements:
                library = imported_progress_games(state, state.selection)
                games = await steam_cache.read_progress(db, user_id, native, library)
                await apply_games(db, state, games, state.selection)
            job.status = SyncStatus.completed
            job.processed_items = job.total_items = len(library)
            await db.commit()
    except SyncCancelled:
        return
    except Exception:
        async with factory() as db:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id, SyncJob.status == SyncStatus.running)
                .values(status=SyncStatus.failed, error_message='Background Steam details interrupted. Resume the import to retry.'))
            await db.commit()


async def running_job(db, job_id):
    job = await db.scalar(select(SyncJob).where(SyncJob.id == job_id).with_for_update().execution_options(populate_existing=True))
    if job is None or job.status != SyncStatus.running:
        raise SyncCancelled()
    return job


async def preparation(factory, user_id, connection_id, job_id):
    """Make the picker usable immediately; achievements belong to step two."""
    async with factory() as db:
        if not await mark_job_running_unless_cancelled(db, job_id, current_step='Preparing Steam library'):
            return
        state = await db.get(SteamConnection, connection_id, with_for_update=True)
        if not state or state.user_id != user_id:
            return
        library=list(state.library)
        wishlist=list(state.wishlist or [])
    from core.steam_targets import classify
    try:
        await classify(factory,[*library, *wishlist])
    except SteamError as error:
        async with factory() as db:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id, SyncJob.status == SyncStatus.running)
                .values(status=SyncStatus.failed, error_message=str(error)))
            await db.commit()
        return
    async with factory() as db:
        state=await db.get(SteamConnection,connection_id,with_for_update=True)
        if not state or state.user_id!=user_id:
            return
        if state.imported:
            job = await running_job(db, job_id)
            job.status = SyncStatus.completed
            await db.commit()
            return
        state.library=await attach_dates(db,state.library)
        state.library = await steam_cache.read_progress(db, user_id, state.steam_id, state.library)
        state.fetched_at = now()
        library = list(state.library)
        job = await running_job(db, job_id)
        job.status, job.current_step = SyncStatus.completed, 'Ready to select games'
        job.processed_items = job.total_items = len(library)
        await db.commit()
    # Publish only public evidence, including games the viewer does not import.
    await steam_cache.save_public(factory, library)


async def attach_dates(db, library, *, public=None):
    public = public if public is not None else await steam_cache.public_metadata(db, [game['app_id'] for game in library])
    return [{**game, **{key:value for key,value in public.get(game['app_id'], {}).items()
        if key in ('poster','release_date','game_class','steam_app_type') and value is not None}} for game in library]


async def apply_games(db, state, library, selected, *, initial=False, add_apps=None, initial_status='completed', statuses=None,
                      ratings=None, completion_dates=None, start_dates=None, progress_only=(), created_works=None,
                      unlock_apps=None):
    """One list write per canonical game; source app counters remain independent."""
    from core import steam_targets
    from core.game_metadata import native_id
    from core.game_release_bundles import original_ids as release_original_ids
    from core.steam_companions import is_excluded
    by_app = {row['app_id']: row for row in library if not is_excluded(row['app_id'])}
    selected = [app for app in selected if not is_excluded(app)]
    additions = set(add_apps or ())
    today = datetime.now(ZoneInfo(state.timezone or 'UTC')).date()
    await catalogue.write_lock(db)
    # Resolve before creating a Steam-only root. Preparation's exact public
    # evidence is authoritative only while recent, complete and unambiguous.
    public = await steam_cache.public_metadata(db, list(selected))
    selected = [app for app in dict.fromkeys(selected) if public.get(app, {}).get('steam_app_type') != 'software']
    mapping = await steam_targets.targets(db, selected)
    canonical_admission = {}
    bundle_targets = set()
    for target in set(mapping.values()):
        work = await db.get(CatalogueEntity, target)
        canonical_admission[target] = bool(work and await native_id(db, work))
        if work and capabilities(work.attributes).game_class == 'bundle':
            bundle_targets.add(target)
    for target in await release_original_ids(db, bundle_targets):
        canonical_admission[target] = False
    # Retargeting itself moves private membership and checkpoints. Reject an
    # orphan or release-only destination before changing either.
    await steam_targets.retarget(db, state, {app: target for app, target in mapping.items()
        if canonical_admission[target]})
    checkpoints, groups = dict(state.checkpoints), {}
    for app in selected:
        if app in mapping and not canonical_admission[mapping[app]]:
            continue
        data = by_app.get(app)
        if data is None:
            continue
        may_add = app in additions or (initial and app not in progress_only)
        identity = await catalogue.resolve_identity(db, 'steam.app', app)
        if app in mapping:
            work = await db.get(CatalogueEntity, mapping[app])
        elif identity:
            work = await db.get(CatalogueEntity, identity.entity_id)
        elif initial or app in additions or app in progress_only:
            evidence = public.get(app, {}).get('igdb_classification')
            native = verified_import_native(evidence)
            if not native or not capabilities({'game_class':evidence.get('game_class','unknown')}).independent:
                continue
            existing = await catalogue.resolve_identity(db, 'igdb.game', native) if native else None
            if existing:
                work = await db.get(CatalogueEntity, existing.entity_id)
                await catalogue.bind_identity(db, work.id, 'steam.app', app, 'igdb',
                    {'igdb_classification': evidence})
            elif may_add:
                identities = [{'namespace': 'steam.app', 'external_id': app}]
                if native:
                    identities.append({'namespace': 'igdb.game', 'external_id': native})
                work = await catalogue.upsert_entity(db, {
                    'kind': 'game', 'name': (public.get(app,{}).get('name') or data['name']) if data['name']==f'Steam {app}' else data['name'], 'image_url': data['poster'],
                    'attributes': {'game_class': evidence['game_class'],
                        **({'igdb_id': native} if native else {}),
                        **({'release_date': data['release_date'], 'release_date_precision': 'day' if len(data['release_date']) == 10 else 'month' if len(data['release_date']) == 7 else 'year'} if data.get('release_date') else {})},
                    'identities': identities,
                }, 'steam')
            else:
                continue
        else:
            continue
        # Every admission path, including combined-app progress targets, must
        # already resolve to a canonical IGDB game. Legacy progress can still
        # sync, but an import/auto-add cannot create another orphan membership.
        if work and may_add:
            if work.id not in canonical_admission:
                canonical_admission[work.id] = bool(await native_id(db, work))
            if not canonical_admission[work.id]:
                continue
        if work and app not in mapping and data.get('game_class') and data['game_class']!='unknown' and (work.field_sources or {}).get('attributes.game_class') in (None,'steam'):
            catalogue.merge_fields(work,{'attributes':{'game_class':data['game_class']}},'igdb')
        if not work or not capabilities(work.attributes).independent:
            continue
        if may_add:
            # Display Steam's usable title immediately, including canonical stubs
            # that were admitted before Steam's library name was available.
            name=data.get('name') or ''
            if name==f'Steam {app}':name=public.get(app,{}).get('name') or name
            if name and name != f'Steam {app}' and (not work.name or work.name.startswith('Steam ')):
                catalogue.merge_fields(work,{'name':name},'steam')
            from core.game_work import work_context, Priority
            from core.game_metadata import request as request_primary
            with work_context(Priority.FIRST_WORKS,f'steam:{state.user_id}'):
                native,primary=await request_primary(db,work)
            if native and not primary['primary_ready']:
                from models.catalogue import MetadataSnapshot
                await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='igdb',
                    MetadataSnapshot.kind=='game',MetadataSnapshot.external_id==native,
                    MetadataSnapshot.fetched_at.is_(None),MetadataSnapshot.lease_until.is_(None)).values(
                    coverage=MetadataSnapshot.coverage.op('||')({'primary_only':True,'priority':'connection'})))
        if data.get('achievement_total') is not None and (identity is None or app in mapping or (work.attributes or {}).get('steam_progress_apps')):
            steam_cache.merge_total(work, app, data['achievement_total'], now())
        groups.setdefault(work.id, (work, []))[1].append(data)
    changed = 0
    releases = await release_original_ids(db, {work.id for work, _ in groups.values()
        if capabilities(work.attributes).game_class == 'bundle'})
    accepted_minutes = {}
    for app in selected:
        prior = checkpoints.get(app, {})
        if 'playtime_minutes' in prior and (work_id := prior.get('work_id')) is not None:
            accepted_minutes[work_id] = accepted_minutes.get(work_id, 0) + prior['playtime_minutes']
    for work, games in groups.values():
        apps={game['app_id'] for game in games}
        if len(apps)>1 and not (work.attributes or {}).get('steam_progress_apps'):
            catalogue.merge_fields(work,{'attributes':{'steam_progress_apps':sorted(apps),
                'steam_primary_app_id':(work.attributes or {}).get('steam_primary_app_id') or
                    ((work.attributes or {}).get('achievement_catalogue') or {}).get('steam_app_id') or sorted(apps)[0]}},'steam')
            for game in games:
                if game.get('achievement_total') is not None:
                    steam_cache.merge_total(work,game['app_id'],game['achievement_total'],now())
        entry = await db.scalar(select(GameEntry).where(GameEntry.user_id == state.user_id, GameEntry.work_id == work.id))
        automatic = any(game['app_id'] in additions for game in games)
        if entry is None and (work.id in releases or not (automatic or initial and apps.difference(progress_only))):
            continue
        before = None if initial else await game_activity.snapshot(db, work, entry, achievements=state.sync_achievements)
        created = entry is None
        if created:
            entry = GameEntry(user_id=state.user_id, work_id=work.id, revision=0, status='planning', listed_at=now())
            db.add(entry)
        priors = {game['app_id']: dict(checkpoints.get(game['app_id'], {})) for game in games}
        previous = (entry.status, entry.start_date, entry.finish_date, entry.total_seconds,
                    entry.achievement_mode, entry.achievement_count, entry.achievement_percentage, entry.score)
        if initial and created:
            # Several Steam apps can contribute to one canonical game. Prefer
            # its primary app's choice, then a stable app ID, regardless of sort.
            primary = (work.attributes or {}).get('steam_primary_app_id')
            status_game = min(games, key=lambda game: (game['app_id'] != str(primary), int(game['app_id'])))
            entry.status = (statuses or {}).get(status_game['app_id'], initial_status)
            if status_game['app_id'] in (ratings or {}):
                entry.score = ratings[status_game['app_id']]
            status_games = [game for game in games if (statuses or {}).get(game['app_id'], initial_status) == entry.status]
            if entry.status in {'playing', 'played'}:
                dates=[value for game in status_games if (value:=(start_dates or {}).get(game['app_id'])) is not None]
                entry.start_date=min(dates) if dates else None
            if entry.status == 'completed':
                dates = []
                for game in status_games:
                    stamp = game.get('last_played')
                    inferred = datetime.fromtimestamp(stamp, ZoneInfo(state.timezone or 'UTC')).date() if stamp else None
                    date = (completion_dates or {}).get(game['app_id'], inferred)
                    if date is not None:
                        dates.append(date)
                entry.finish_date = max(dates) if dates else None
                if entry.completion_seconds is None:
                    entry.completion_source = 'unknown'
        if created and automatic:
            for prior in priors.values():
                prior['start_pending'] = True
        if state.auto_add_games and any(prior.get('start_pending') for prior in priors.values()):
            if entry.status != 'planning' or entry.start_date is not None:
                for prior in priors.values():
                    prior['start_pending'] = False
            elif sum(game['playtime_minutes'] for game in games) > 30:
                entry.status, entry.start_date = 'playing', today
                for prior in priors.values():
                    prior['start_pending'] = False
        if state.sync_playtime:
            prior_minutes = accepted_minutes.get(work.id, 0)
            if initial or work.id not in accepted_minutes:
                observed_minutes = prior_minutes + sum(game['playtime_minutes'] - priors[game['app_id']].get('playtime_minutes', 0) for game in games)
                entry.total_seconds = max(entry.total_seconds or 0, round_game_seconds(observed_minutes * 60))
            else:
                delta = sum(max(0, game['playtime_minutes'] - priors[game['app_id']].get('playtime_minutes', 0)) for game in games)
                # Apply the difference of rounded cumulative counters. Raw checkpoints
                # carry sub-tenth progress across polls and keep retries idempotent.
                rounded_delta = round_game_seconds((prior_minutes + delta) * 60) - round_game_seconds(prior_minutes * 60)
                if rounded_delta:
                    entry.total_seconds = (entry.total_seconds or 0) + rounded_delta
        if state.sync_achievements:
            counts = [game.get('achievement_count') if game.get('achievement_count') is not None
                      else priors[game['app_id']].get('achievement_count') for game in games]
            counts.extend(prior.get('achievement_count') for native,prior in checkpoints.items()
                if native in selected and native not in apps and prior.get('work_id')==work.id)
            if all(count is not None for count in counts):
                entry.achievement_mode, entry.achievement_count = 'count', sum(counts)
                _, total, _ = game_tracking.achievement_metadata(work)
                entry.achievement_percentage = 100 * entry.achievement_count / total if total and entry.achievement_count <= total else None
        current = (entry.status, entry.start_date, entry.finish_date, entry.total_seconds,
                   entry.achievement_mode, entry.achievement_count, entry.achievement_percentage, entry.score)
        if created or previous != current:
            entry.revision = (entry.revision or 0) + 1
            await db.flush()
            if initial and created:
                await game_activity.record_import(db, entry, timezone_name=state.timezone or 'UTC')
                if created_works is not None:
                    created_works.add(work.id)
            elif not initial:
                after = await game_activity.snapshot(db, work, entry, achievements=state.sync_achievements)
                # Late import enrichment establishes source counters; it is not
                # newly earned progress, even when public game metadata is new.
                if state.sync_achievements and any(prior.get('achievement_count') is None for prior in priors.values()):
                    before['achievements'] = after['achievements']
                await game_activity.record(db, entry, before, after)
            changed += 1
        for game in games:
            app = game['app_id']
            checkpoints[app] = {**priors[app], 'work_id': work.id, 'entry_id': entry.id,
                'observed_playtime_minutes': game['playtime_minutes'],
                **({'last_played': game['last_played']} if game.get('last_played') is not None else {}),
                **({'playtime_minutes': max(priors[app].get('playtime_minutes', 0), game['playtime_minutes'])} if state.sync_playtime else {}),
                **({'achievement_count': game['achievement_count']} if state.sync_achievements and game.get('achievement_count') is not None else {}),
                **({'achievement_checked_at': game['achievement_checked_at']} if game.get('achievement_checked_at') else {})}
        if state.sync_achievements and (unlock_apps is None or any(game['app_id'] in unlock_apps for game in games)):
            unlock_games = games if unlock_apps is None else [game for game in games if game['app_id'] in unlock_apps]
            for game in unlock_games:
                await steam_cache.sync_cached_unlocks(db, state.user_id, state.steam_id, work.id, game['app_id'])
    state.checkpoints = checkpoints
    from core.list_categories import restore_populated
    await restore_populated(db, state.user_id)
    return changed


def achievement_due(row, prior, stamp):
    checked = prior.get('achievement_checked_at')
    return (row['playtime_minutes'] != prior.get('observed_playtime_minutes')
            or row.get('last_played') is not None and row['last_played'] != prior.get('last_played')
            or not checked or datetime.fromisoformat(checked) <= stamp - timedelta(days=1))


def changed_progress_apps(library, target_ids, checkpoints):
    """Return imported apps whose Steam counters changed since the last pull.

    Steam still requires a full OwnedGames read to discover additions and
    removals.  The expensive local reconciliation only needs these exact
    counter changes, plus apps deliberately refreshed for achievements.
    """
    changed = set()
    for row in library:
        app = row['app_id']
        if app not in target_ids:
            continue
        prior = checkpoints.get(app, {})
        observed = prior.get('observed_playtime_minutes', prior.get('playtime_minutes'))
        if row['playtime_minutes'] != observed or (
                row.get('last_played') is not None and row.get('last_played') != prior.get('last_played')):
            changed.add(app)
    return changed

async def run_steam_sync(user_id, job_id, _a=0, _b=0, connection_id=None):
    from db import AsyncSessionLocal
    await sync(AsyncSessionLocal, user_id, job_id, connection_id)


async def sync(factory, user_id, job_id, connection_id):
    from core.game_work import work_context, Priority
    with work_context(Priority.CONNECTION,f'user:{user_id}',replace=True):
        return await _sync(factory,user_id,job_id,connection_id)


async def _sync(factory, user_id, job_id, connection_id):
    async with factory() as db:
        if not await mark_job_running_unless_cancelled(db, job_id, current_step='Syncing Steam'):
            return
        state = await db.get(SteamConnection, connection_id)
        if not state or state.user_id != user_id or not state.imported or not allowed(await db.get(User, user_id)):
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed,
                error_message='Steam connection is not ready or Games access is unavailable.'))
            await db.commit()
            return
        native, generation = state.steam_id, state.generation
        from core.steam_companions import reconcile_state
        await reconcile_state(db, state)
        await db.commit()
        selected, checkpoints, known = list(state.selection), dict(state.checkpoints), set(state.known_apps)
        active_entries = dict((await db.execute(select(GameEntry.work_id, GameEntry.id).where(
            GameEntry.user_id == user_id,
            GameEntry.work_id.in_([value['work_id'] for value in checkpoints.values() if value.get('work_id')])))).all())
        # A replacement entry needs the full Steam baseline, even if it was
        # deleted and re-added between two polls. Older checkpoints lack IDs.
        selected = [app for app in selected if (prior := checkpoints.get(app))
                    and (entry_id := active_entries.get(prior.get('work_id'))) is not None
                    and prior.get('entry_id', entry_id) == entry_id]
        achievements_enabled, playtime_enabled, auto_add = state.sync_achievements, state.sync_playtime, state.auto_add_games
        wishlist_enabled = state.sync_wishlist
    try:
        if not achievements_enabled and not playtime_enabled and not auto_add and not wishlist_enabled:
            async with factory() as db:
                job = await running_job(db, job_id)
                job.status, job.current_step = SyncStatus.completed, 'Steam sync disabled'
                await db.commit()
            return
        source = SteamSource(factory)
        from core.steam_companions import fold_library, is_excluded
        library = fold_library(await source.library(native, include_appinfo=bool(auto_add or wishlist_enabled or not known)))
        wishlist, wishlist_error = None, None
        if wishlist_enabled:
            try:
                wishlist = await source.wishlist(native)
            except SteamError as error:
                wishlist_error = str(error)
        additions = {row['app_id'] for row in library} - known if auto_add else set()
        target_ids = set(selected) | additions
        async with factory() as db:
            all_games = [*library, *(wishlist or [])]
            public = await steam_cache.public_metadata(db, [game['app_id'] for game in all_games])
        # A recurring import still sees the complete Steam library, but exact
        # classification is only useful for new apps or evidence that has
        # expired.  Reclassifying every imported app every 15 minutes added a
        # large amount of database work without changing the result.
        from core.steam_targets import classify, listed_work_map
        from core.steam_software import KIND as SOFTWARE_KIND
        classification_cutoff = now() - timedelta(days=30)
        async with factory() as db:
            software_snapshot = await db.scalar(select(MetadataSnapshot).where(
                MetadataSnapshot.provider == 'steam', MetadataSnapshot.kind == SOFTWARE_KIND,
                MetadataSnapshot.external_id == 'all'))
        software_refresh_due = not software_snapshot or (
            software_snapshot.expires_at is not None and software_snapshot.expires_at <= now())
        classification_games = []
        for game in [*library, *(wishlist or [])]:
            app = game['app_id']
            evidence = public.get(app, {}).get('igdb_classification')
            checked = evidence.get('checked_at') if isinstance(evidence, dict) else public.get(app, {}).get('classification_checked_at')
            try:
                stale = checked is None or datetime.fromisoformat(checked) <= classification_cutoff
            except (TypeError, ValueError):
                stale = True
            if app not in known or stale or software_refresh_due:
                classification_games.append(game)
        if classification_games:
            await classify(factory, classification_games)
        async with factory() as db:
            if classification_games:
                # Classification can add software exclusions and exact IGDB
                # evidence. Refresh the shared public view before progress
                # filtering and reconciliation so this poll uses the result.
                public = await steam_cache.public_metadata(db, [game['app_id'] for game in all_games])
            library = await attach_dates(db, library, public=public)
            library = await steam_cache.read_progress(db, user_id, native, library)
            # Match only currently owned apps against this user's list. Reuse
            # the poll's public evidence, including exact IGDB-only matches.
            unlinked = {row['app_id'] for row in library if row.get('steam_app_type') != 'software'} - set(selected)
            matches = await listed_work_map(db, user_id, unlinked, public=public) if (
                unlinked and (achievements_enabled or playtime_enabled)) else {}
            linked = set(matches)
            target_ids |= linked
            additions -= linked
        pending = [row for row in library if row['app_id'] in target_ids and row.get('steam_app_type') != 'software' and achievements_enabled and row['achievement_refresh_due']]
        pending.sort(key=lambda row: (not achievement_due(row, checkpoints.get(row['app_id'], {}), now()),
                                     checkpoints.get(row['app_id'], {}).get('achievement_checked_at', '')))
        requests, patches = 0, {}
        for offset in range(0, min(len(pending), 100), 4):
            values, count = await steam_cache.load_progress(
                factory, user_id, native, pending[offset:min(offset+4, 100)], source,
                include_change_markers=True)
            requests += count
            patches.update({row['app_id']: row for row in values})
            async with factory() as db:
                await raise_if_cancelled(db, job_id)
        library = [patches.get(row['app_id'], row) for row in library]
        refreshed_apps = {app for app, row in patches.items() if row.pop('_progress_refreshed', False)}
        unlock_apps = {app for app, row in patches.items() if row.pop('_achievement_flags_changed', False)}
        changed_playtime_apps = changed_progress_apps(library, target_ids, checkpoints)
        changed_apps = refreshed_apps | changed_playtime_apps | additions | linked
        async with factory() as db:
            await game_tracking.lock_owner(db, user_id)
            await raise_if_cancelled(db, job_id)
            state = await db.get(SteamConnection, connection_id, with_for_update=True)
            if not state or state.generation != generation:
                raise SteamError('Steam connection changed during sync. Retry the sync.')
            from core.steam_wishlist import handoff_purchases, apply as apply_wishlist
            handed_off = await handoff_purchases(db, state, library) if wishlist_enabled else []
            linked -= set(handed_off)
            # Discard counters from deleted entries. A progress-only match
            # cannot recreate a game removed while provider reads were in flight.
            legacy = {app: active_entries[checkpoints[app]['work_id']] for app in selected
                      if 'entry_id' not in checkpoints[app]}
            if linked or legacy:
                state.checkpoints = {
                    app: {**prior, 'entry_id': legacy[app]} if app in legacy else prior
                    for app, prior in state.checkpoints.items() if app not in linked}
            selected = list(dict.fromkeys([*selected, *handed_off, *sorted(linked)]))
            changed_apps |= set(handed_off)
            # A canonical game can have several Steam apps contributing
            # progress. Include the other selected apps for an affected work
            # so aggregation keeps every app's prior counters, while
            # unaffected works stay out of reconciliation entirely.
            affected_work_ids = {checkpoints[app].get('work_id') for app in changed_apps
                                 if checkpoints.get(app, {}).get('work_id') is not None}
            affected_work_ids.update(matches.values())
            affected_work_apps = {app for app in selected
                                  if checkpoints.get(app, {}).get('work_id') in affected_work_ids}
            apply_ids = [app for app in dict.fromkeys([*selected, *sorted(additions)])
                         if app in changed_apps | affected_work_apps]
            changed = await apply_games(db, state, library, apply_ids, add_apps=additions | set(handed_off),
                                       progress_only=linked, unlock_apps=unlock_apps - linked) if apply_ids else 0
            selected = [app for app in selected if app in state.checkpoints]
            wishlist_result = await apply_wishlist(db, state, wishlist, library) if wishlist is not None else {}
            # Failed admissions remain new on the next sync. Previously declined
            # or deleted apps stay in known and cannot be resurrected.
            state.known_apps = sorted((known | ({row['app_id'] for row in library} - additions)
                | {app for app in additions if app in state.checkpoints}) - {app for app in state.known_apps if is_excluded(app)})
            state.selection = list(dict.fromkeys([*selected, *sorted(app for app in additions if app in state.checkpoints)]))
            # Cached unlock projection verifies membership in the saved selection.
            if achievements_enabled and linked:
                await db.flush()
                for app in linked.intersection(state.selection):
                    await steam_cache.sync_cached_unlocks(db, user_id, native, state.checkpoints[app]['work_id'], app)
            job = await running_job(db, job_id)
            job.status, job.current_step = SyncStatus.completed, 'Steam up to date'
            job.total_items = job.processed_items = len(target_ids)
            job.stats = {'updated': changed, 'reconciled': len(apply_ids), 'added': len(state.selection) - len(selected),
                         'achievement_requests': requests, 'library_requests': 1, **wishlist_result}
            unknown = sum(row.get('achievement_count') is None for row in patches.values())
            job.warnings = [f'Achievements unavailable for {unknown} games; existing progress was preserved.'] if unknown else []
            if wishlist_error:
                job.warnings = [*(job.warnings or []), wishlist_error]
            await db.commit()
        public_updates = refreshed_apps | changed_playtime_apps | additions | set(handed_off)
        await steam_cache.save_public(factory, [row for row in library if row['app_id'] in public_updates])
        from core.steam_artwork import refresh as refresh_artwork
        await refresh_artwork(factory, library)
    except SyncCancelled:
        return
    except Exception as error:
        async with factory() as db:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id, SyncJob.status.in_((SyncStatus.pending, SyncStatus.running)))
                .values(status=SyncStatus.failed, error_message=str(error)[:1000] if isinstance(error, SteamError) else 'Steam sync failed. Retry later.'))
            await db.commit()

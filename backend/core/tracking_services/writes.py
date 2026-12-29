# ruff: noqa
from ._shared import *

async def refresh_imminent_airtime_for_write(db, media, user_id):
    from core.tracking_metadata import airtime_cache_needs_refresh
    if not airtime_cache_needs_refresh(media, media.status):
        return
    from core.tracking_episode_loading import ensure
    try:
        state = await asyncio.wait_for(ensure(db, media, user_id, wait_for_refresh=True), timeout=12)
    except TimeoutError:
        raise HTTPException(409, 'Episode metadata is still loading. Try again shortly.') from None
    if state.get('ready'):
        await db.refresh(media)
    if state.get('pending') and airtime_cache_needs_refresh(media, media.status):
        raise HTTPException(409, 'Episode metadata is still loading. Try again shortly.')

async def save_episode_progress(media_id: Annotated[int, Path(gt=0)], episode_id: Annotated[int, Path(gt=0)],
        body: EpisodeProgressPatch, background_tasks: BackgroundTasks,
        db: Annotated[AsyncSession, Depends(get_db, scope="function")], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _save_entry(media_id, EntryPatch(confirm_rollback=body.confirm_rollback), background_tasks, db, viewer,
        episode_change=(episode_id, body.watched), preserve_status=True, direct_episode=True)

async def save_season_progress(media_id: int, season_number: int, body: SeasonProgressPatch,
                               background_tasks: BackgroundTasks,
                               db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    media = await db.get(Media, media_id)
    if not media or media.media_type != MediaType.series or season_number <= 0:
        raise HTTPException(404, 'Regular season not found')
    await refresh_imminent_airtime_for_write(db, media, viewer.id)
    await db.execute(select(User.id).where(User.id == viewer.id).with_for_update())
    episodes = await released_episodes(db, media)
    positions = [i for i, e in enumerate(episodes) if e.season_number == season_number]
    if not positions:
        raise HTTPException(409, 'Released episode metadata is needed before changing this season')
    endpoint = episodes[positions[-1] if body.watched else positions[0]].id
    return await _save_entry(media_id, EntryPatch(confirm_rollback=body.confirm_rollback),
                             background_tasks, db, viewer, episode_change=(endpoint, body.watched), preserve_status=True)

async def save_entry(media_id: int, body: EntryPatch, background_tasks: BackgroundTasks,
                     db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    media = await db.get(Media, media_id)
    needs_episodes = body.progress is not None or body.mark_released_watched or body.status == 'completed'
    if (not body.series_editor and media and media.media_type == MediaType.series and needs_episodes
            and (media.tmdb_id or media.tvdb_id) and not (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at')):
        # A genuinely uncached title may be edited before its background read
        # finishes. Join that public acquisition before taking any account lock.
        from asyncio import get_running_loop, sleep, wait_for
        from core.tracking_episode_loading import ensure
        deadline = get_running_loop().time() + 30
        while True:
            try:
                status = await wait_for(ensure(db, media, viewer.id), max(.001, deadline - get_running_loop().time()))
            except TimeoutError:
                raise HTTPException(409, 'Episode metadata is still loading. Try again shortly.') from None
            await db.refresh(media)
            if (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
                break
            if status.get('error') or not status['pending'] or get_running_loop().time() >= deadline:
                raise HTTPException(409, 'Episode metadata is still loading. Try again shortly.')
            await db.commit()
            await sleep(1)
    return await _save_entry(media_id, body, background_tasks, db, viewer)

async def _save_entry(media_id: int, body: EntryPatch, background_tasks: BackgroundTasks,
                     db: AsyncSession, viewer: User, *, episode_change: tuple[int, bool] | None = None,
                     preserve_status: bool = False, direct_episode: bool = False):
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, "Title not found")
    if episode_change and media.media_type != MediaType.series:
        raise HTTPException(404, 'Series not found')
    if media.media_type == MediaType.series and (episode_change or body.series_editor or body.progress is not None
                                                or body.mark_released_watched or body.status == 'completed'):
        await refresh_imminent_airtime_for_write(db, media, viewer.id)
    # Serialize edits for this user, including first insertion of a title.
    await db.execute(select(User.id).where(User.id == viewer.id).with_for_update())
    entry = await db.scalar(select(TrackedEntry).where(
        TrackedEntry.user_id == viewer.id, TrackedEntry.media_id == media_id).with_for_update())
    favorite_row = await db.get(MediaFavorite, (viewer.id, media_id))
    if entry and favorite_row is not None:
        entry.favorite = True
    if 'favorite' in body.model_fields_set:
        if body.favorite is None:
            raise HTTPException(422, 'favorite cannot be null')
        if body.favorite and favorite_row is None:
            db.add(MediaFavorite(user_id=viewer.id, media_id=media_id))
        elif not body.favorite and favorite_row is not None:
            await db.delete(favorite_row)
        if entry:
            entry.favorite = body.favorite
        from core.favorite_sync import local_edit
        if await local_edit(db, viewer.id, media_id, body.favorite):
            from core.local_outbound import dispatch_queued_tracking_actions
            background_tasks.add_task(dispatch_queued_tracking_actions, viewer.id)
        if body.model_fields_set == {'favorite'}:
            await db.commit()
            if entry:
                await db.refresh(entry)
            result = {**(tracking_projection.entry_data(entry, media, True) if entry else tracking_projection.media_data(media)),
                      'favorite': body.favorite, 'status': entry.status if entry else None, 'delivery_job_id': None,
                      'availability_dot': False, 'availability_reason': None}
            if entry and media.media_type == MediaType.series:
                result['availability_dot'], result['availability_reason'] = await season_releases.media_availability_dot(db, viewer.id, media, entry.status)
            return result
    was_new_entry = entry is None
    previous = entry.status if entry else None
    old_start_date = entry.start_date if entry else None
    old_finish_date = entry.finish_date if entry else None
    old_progress = entry.progress if entry else 0
    old_score = effective_score(entry.rating_mode, entry.manual_score, entry.season_scores) if entry else None
    old_season_scores = dict(entry.season_scores or {}) if entry else {}
    series_patch = body.series_editor
    deleting_season = series_patch is not None and series_patch.action == 'delete_season'
    scoped_progress = bool(series_patch and series_patch.progress_seasons)
    if scoped_progress and 'status' not in body.model_fields_set:
        preserve_status = True
    season_completion_action = series_patch is not None and series_patch.action in ('complete_season', 'resume_season')
    date_endpoints = {}
    observed_season_finishes = set()
    finish_intent = 'finish_date' in body.model_fields_set and body.finish_date is not None
    if media.media_type == MediaType.series and finish_intent and series_patch is None:
        series_patch = SeriesEditorPatch()
    series_context = None
    desired_editor = None
    observed_endpoint = None
    progress_endpoints = {}
    alternate_scores = {}
    old_alternate_scores = {}
    previous_season_number = None
    if series_patch and (media.media_type != MediaType.series or
                         (tracking_projection.is_anime(media) and not await anime_is_visible(db))):
        raise HTTPException(404, 'Series not found')
    if deleting_season:
        if not body.confirm_rollback:
            raise HTTPException(409, 'Confirm deletion of this seasonâ€™s tracking history.')
        if entry is None:
            raise HTTPException(404, 'Tracked series not found')
        if (body.model_fields_set - {'series_editor', 'confirm_rollback'}
                or series_patch.model_fields_set - {'action', 'season_number', 'revision'}):
            raise HTTPException(422, 'Delete the season separately from other edits.')
        preserve_status = True
    if series_patch and (series_patch.action or scoped_progress or series_patch.seasons or series_patch.season_statuses
                         or body.status is not None or finish_intent or body.progress is not None):
        series_context = await series_editor_context(db, media, viewer.id)
        previous_season_number = series_context.progress_season()
        if series_patch.seasons and series_patch.order != series_context.order:
            raise HTTPException(409, {'code': 'series_editor_changed', 'airing': series_context.airing()})
        selected_status = body.status.value if body.status else previous
        completes_series = selected_status == 'completed' and body.status is not None and not season_completion_action
        if completes_series or series_patch.action or scoped_progress:
            if not (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
                raise HTTPException(409, 'Episode metadata is still loading. Try again shortly.')
            if deleting_season:
                season_episode_ids = series_context.season_deletion_ids(series_patch)
                desired_editor = series_context.watched - season_episode_ids
            else:
                desired_editor, observed_endpoint = series_context.resolve(series_patch, selected_status, completes_series)
            if series_patch.action == 'position' and series_patch.episode_count == 0:
                observed_endpoint = None  # Prior coverage is not an observation of its finale.
            if series_patch.season_progress:
                if (series_patch.progress_season is not None
                        or series_patch.action not in (None, 'position', 'complete_season', 'resume_season')):
                    raise HTTPException(422, 'Choose compatible season progress edits.')
                if series_patch.revision != series_context.revision or series_patch.order != series_context.order:
                    raise HTTPException(409, {'code': 'series_editor_changed', 'airing': series_context.airing()})
                desired_editor, progress_endpoints = series_context.apply_season_progress(
                    series_patch.season_progress, desired_editor)
                if observed_endpoint not in desired_editor:
                    observed_endpoint = progress_endpoints[max(progress_endpoints)] if progress_endpoints else None
        valid_groups = {(n, membership_key(episodes)) for n, episodes, _ in series_context.groups}
        known_seasons = set(series_context.metadata)
        if series_patch.season_statuses and (series_patch.order != series_context.order
                or series_patch.revision != series_context.revision
                or not series_patch.season_statuses.keys() <= (known_seasons | {n for n, _ in valid_groups})):
            raise HTTPException(409, {'code': 'series_editor_changed', 'airing': series_context.airing()})
        seen = set()
        scores = {series_patch.season_number: None} if deleting_season else {}
        for edit in series_patch.seasons:
            key = edit.season_number, edit.membership
            metadata_score = (edit.season_number in known_seasons and edit.membership == membership_key([])
                and not {'start_date', 'completion_date'} & edit.model_fields_set)
            if (key not in valid_groups and not metadata_score) or key in seen:
                raise HTTPException(409, 'The season grouping changed. Reopen the editor and try again.')
            seen.add(key)
            if 'score' in edit.model_fields_set:
                try:
                    scores[edit.season_number] = normalize_score(edit.score, 0.1)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
        observed_season_finishes = set(series_context.finish_targets(
            [edit for edit in series_patch.seasons if not edit.completion_preset]))
        series_date_sets_progress = finish_intent and series_patch.action != 'position' and not scoped_progress
        date_endpoints = series_context.finish_targets(series_patch.seasons,
            body.finish_date if series_date_sets_progress else None)
        if date_endpoints:
            if not (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
                raise HTTPException(409, 'Episode metadata is still loading. Try again shortly.')
            if series_patch.revision and series_patch.revision != series_context.revision:
                raise HTTPException(409, {'code': 'series_editor_changed', 'airing': series_context.airing()})
            released = series_context.released
            observed_endpoint = next(episode.id for episode in reversed(released) if episode.id in date_endpoints)
            through = {series_context.positions[episode_id] for episode_id in date_endpoints}
            coverage = {episode.id for episode in released if any(
                series_context.positions[episode.id][0] == number and series_context.positions[episode.id][1] <= count
                for number, count in through)}
            if series_date_sets_progress:
                coverage.update(episode.id for episode in released)
            desired_editor = (desired_editor if desired_editor is not None else series_context.watched) | coverage
        if series_context.order == 'tmdb:aired' and scores:
            body.season_scores = {**(body.season_scores or {}), **{str(n): score for n, score in scores.items()}}
        else:
            alternate_scores = scores
        if series_patch.action == 'catch_up':
            body.status = TrackingStatus('watching')
            body.model_fields_set.discard('finish_date')
        elif series_patch.action == 'complete_previous':
            body.status = TrackingStatus('completed')
        elif season_completion_action:
            body.status = None
            body.model_fields_set.discard('status')
            if (series_patch.action == 'complete_season' and selected_status == 'watching'
                    and not any(value == 'watching' for key, value in series_context.season_statuses.items()
                                if key != str(series_patch.season_number))
                    and all(episode.id in desired_editor for episode in series_context.released)):
                body.status = TrackingStatus('completed')
        if series_patch.watch_date and series_patch.watch_date > date.today() + timedelta(days=1):
            raise HTTPException(422, 'Watch date cannot be in the future')
    added_watched_ids: set[int] = set()
    removed_watched_ids: set[int] = set()
    if entry is None:
        # An explicit user edit re-adds a previously deleted entry. Imports never
        # do this; they honor the marker until the user makes this choice.
        await db.execute(delete(TrackingDeletion).where(TrackingDeletion.user_id==viewer.id,TrackingDeletion.media_id==media_id))
        await db.execute(delete(SyncReview).where(SyncReview.user_id==viewer.id,SyncReview.media_id==media_id,SyncReview.kind=='outbound_pending'))
        entry = TrackedEntry(user_id=viewer.id, media_id=media_id, status="planning", rating_mode="manual", season_scores={}, progress=0, favorite=favorite_row is not None, rewatch_count=0)
        db.add(entry)
    fields = body.model_fields_set
    reopened_seasons = set()
    if scoped_progress and series_context.manual_completions:
        reduced_seasons = {series_context.positions[episode_id][0]
                           for episode_id in series_context.watched - desired_editor}
        reopened_seasons = {number for number in series_patch.progress_seasons
                            if number in reduced_seasons or series_patch.season_statuses.get(number) == 'watching'}
    if season_completion_action or deleting_season or reopened_seasons:
        overrides = dict(entry.manual_season_completions or {})
        dates = dict(series_context.manual_completions)
        key = str(series_patch.season_number)
        if series_patch.action == 'complete_season':
            dates.setdefault(key, (series_patch.watch_date or date.today()).isoformat())
        elif season_completion_action or deleting_season:
            dates.pop(key, None)
        for number in reopened_seasons:
            dates.pop(str(number), None)
        if dates:
            overrides[series_context.order] = dates
        else:
            overrides.pop(series_context.order, None)
        entry.manual_season_completions = overrides or None
    local_status_decision = 'status' in fields
    if body.season_scores is not None and media.media_type != MediaType.series:
        raise HTTPException(422, "Movies do not have season ratings")
    if body.rating_mode == 'average' and media.media_type != MediaType.series:
        raise HTTPException(422, "Only shows can average season ratings")
    if body.season_scores and any(body.season_scores.values()) and not any(entry.season_scores.values()) and body.rating_mode is None:
        raise HTTPException(409, "Choose average seasons or a separate show score")
    status = body.status.value if body.status else entry.status
    today = datetime.now(timezone.utc).date()
    entry.start_date, entry.finish_date = default_dates(previous, status, entry.start_date, entry.finish_date, today)
    if series_context and series_context.groups and 'start_date' not in fields:
        # A Watching transition belongs to the selected season, not always S1.
        entry.start_date = old_start_date
    entry.status = status
    if series_patch and series_patch.list_placement:
        if 'status' not in fields or status not in ('paused', 'dropped'):
            raise HTTPException(422, 'Series list placement requires a paused or dropped status.')
        entry.series_list_status = status if series_patch.list_placement == 'series' else None
    elif 'status' in fields and status != previous:
        entry.series_list_status = None
    for name in ("manual_score", "rating_mode", "favorite", "notes", "start_date", "finish_date", "rewatch_count"):
        if name in fields:
            value = getattr(body, name)
            if value is None and name in ("rating_mode", "favorite", "rewatch_count"):
                raise HTTPException(422, f"{name} cannot be null")
            setattr(entry, name, value)
    if series_patch and old_progress == 0 and 'finish_date' in fields:
        entry.finish_date_source = 'series' if entry.finish_date else None
    series_start_override = None
    if media.media_type == MediaType.series and 'start_date' in fields:
        series_start_override = (entry.start_date,)
        entry.start_date_source = 'manual'
    if body.season_scores is not None:
        entry.season_scores = {**entry.season_scores, **body.season_scores}
    episodes = []
    completing_series = media.media_type == MediaType.series and status == 'completed' and previous != 'completed'
    if (series_patch and completing_series and old_progress == 0 and not old_finish_date
            and 'finish_date' not in fields and series_patch.watch_date):
        entry.finish_date = series_patch.watch_date
    status_driven_movie = media.media_type == MediaType.movie and 'status' in fields
    date_driven_movie = media.media_type == MediaType.movie and finish_intent
    if body.progress is not None or body.mark_released_watched or completing_series or status_driven_movie or date_driven_movie or episode_change or desired_editor is not None:
        if media.media_type == MediaType.series and not (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
            raise HTTPException(409, 'Refresh episode metadata on the title page before changing progress')
        episodes = series_context.released if desired_editor is not None else (
            [media] if status_driven_movie or date_driven_movie else await released_episodes(db, media))
        unmapped = set()
        if desired_editor is not None and series_context.order != 'tmdb:aired':
            selected_ids = {episode.id for episode in episodes}
            extras = [episode for episode in await released_episodes(db, media) if episode.id not in selected_ids]
            episodes = [*episodes, *extras]
            unmapped = {episode.id for episode in extras}
        if date_driven_movie:
            target = 1
        elif status_driven_movie:
            target = 1 if status == 'completed' else old_progress if status == previous else 0
        else:
            target = len(episodes) if body.mark_released_watched or completing_series else body.progress
        if not episodes or (target is not None and target > len(episodes)):
            raise HTTPException(409, "Released episode metadata is needed before changing progress")
        ids = [m.id for m in episodes]
        watched = set((await db.execute(select(WatchEvent.media_id).where(WatchEvent.user_id == viewer.id, WatchEvent.media_id.in_(ids), WatchEvent.completed.is_(True)))).scalars())
        if episode_change:
            episode_id, episode_watched = episode_change
            if episode_id not in ids:
                raise HTTPException(409, 'A released episode from this series is required')
            target = ids.index(episode_id) + int(episode_watched)
            if episode_watched:
                target = max(target, max((index + 1 for index, mid in enumerate(ids) if mid in watched), default=0))
        if desired_editor is not None:
            desired = desired_editor.intersection(ids)
            if unmapped:
                desired |= unmapped if completes_series and series_patch.action is None else watched & unmapped
            target = len(desired)
            marking = [ep for ep in episodes if ep.id in desired and ep.id not in watched]
            removing = watched - desired
        else:
            desired = set(ids[:target])
            marking = [ep for ep in episodes[:target] if not preserve_status or ep.id not in watched]
            removing = watched.intersection(ids[target:]) if not status_driven_movie else set()
            if media.media_type == MediaType.series and target and (
                    (direct_episode and episode_change and episode_change[1])
                    or (body.progress is not None and target == old_progress + 1)):
                observed_endpoint = ids[target - 1] if not episode_change else episode_change[0]
        from core.watch_dates import inferred_watch_datetime
        completion_evidence_date = body.finish_date if finish_intent else entry.finish_date if entry.status == 'completed' and not preserve_status else None
        inferred_watched_at = inferred_watch_datetime(completion_evidence_date)
        # A user's explicit progress edit is better date evidence than an
        # unrelated episode's title-wide Stremio clock.
        from core.watch_dates import replace_inferred_watch_date
        shared_events = (await db.execute(select(WatchEvent).where(
            WatchEvent.user_id == viewer.id, WatchEvent.media_id.in_([episode.id for episode in marking]),
            WatchEvent.completed.is_(True), WatchEvent.date_shared.is_(True)))).scalars().all()
        for event in shared_events:
            replace_inferred_watch_date(event, inferred_watched_at, inferred=True)
        # Watch events are canonical. A cached aggregate can lag after a
        # catalogue refresh, so only later watched events make this a rollback.
        # Status alone changes the movie's current 0/1 progress, not its past
        # viewing history. An explicit progress rollback still removes history.
        rollback = bool(removing)
        if rollback and not body.confirm_rollback:
            if scoped_progress:
                raise HTTPException(409, {'code': 'watch_rollback_required',
                    'message': 'Confirm removing watched episodes and their recorded dates from the edited seasons.'})
            if preserve_status:
                raise HTTPException(409, {'code': 'watch_rollback_required',
                    'message': 'This removes watched progress and deletes the recorded watch dates and evidence for this and all later episodes.'})
            raise HTTPException(409, "Confirm marking later episodes unwatched")
        observed_progress = set(progress_endpoints.values())
        for episode in marking:
            if episode.id not in watched or (media.media_type == MediaType.movie and old_progress == 0 and previous != 'completed'):
                bulk_series_finish = completing_series and series_patch and series_patch.action is None and finish_intent
                observed = ((episode.id == observed_endpoint and not bulk_series_finish)
                            or episode.id in observed_progress or episode.id in observed_season_finishes
                            or date_driven_movie)
                db.add(WatchEvent(user_id=viewer.id, media_id=episode.id, completed=True,
                    watched_at=inferred_watch_datetime(date_endpoints.get(episode.id) or (body.finish_date if date_driven_movie else series_patch.watch_date if series_patch else None)) if observed else inferred_watched_at,
                    date_inferred=not observed))
                added_watched_ids.add(episode.id)
        if rollback:
            removed_watched_ids = removing
            await db.execute(delete(WatchEvent).where(WatchEvent.user_id == viewer.id,
                WatchEvent.media_id.in_(removing if desired_editor is not None else ids[target:])))
            from core.activity import reconcile_unwatched_activity
            await reconcile_unwatched_activity(db, user_id=viewer.id, media=media,
                                               episodes=episodes, watched_ids=desired, removed_ids=removing)
        entry.progress = target
        if 'status' not in fields and target > 0 and not (date_endpoints or date_driven_movie) and (not preserve_status or was_new_entry):
            # Watching later episodes resumes paused/dropped titles, while a
            # completed title remains completed even when correcting history.
            from core.tracking_rules import observed_status
            complete = target == len(episodes)
            entry.status = ('watching' if previous in (None, 'planning', 'paused', 'dropped') else previous
                            ) if series_patch else observed_status(previous, complete, True)
            entry.start_date, entry.finish_date = default_dates(previous, entry.status, entry.start_date, entry.finish_date, today)
            if series_context and series_context.groups and 'start_date' not in fields:
                entry.start_date = old_start_date
            local_status_decision = entry.status != previous
    if local_status_decision:
        mark_status_change(entry, 'local')
    if series_context:
        from core.series_editor import update_season_statuses
        update_season_statuses(entry, series_context, series_patch, desired_editor,
                               series_status=entry.status if 'status' in fields else None)
    if series_context and series_patch.action == 'position':
        cursor = series_context.cursor_for(series_patch)
        entry.season_cursor = cursor if not series_patch.season_progress and (
            not date_endpoints or desired_editor == series_context.resolve(series_patch, status, False)[0]) else None
    if deleting_season:
        from core.season_completion import clear_season_evidence
        removed_watched_ids |= await clear_season_evidence(db, entry, series_context.order,
            series_patch.season_number, season_episode_ids)
        if (entry.season_cursor or {}).get('season_number') == series_patch.season_number:
            entry.season_cursor = None
        if (entry.latest_episode_activity or {}).get('episode_id') in season_episode_ids:
            entry.latest_episode_activity = None
        if series_context.groups and series_patch.season_number == series_context.groups[0][0]:
            entry.start_date = entry.start_date_source = None
    from core.series_playback import has_active_playback, remember_episode
    playback_edited = False
    if series_context:
        saved_activity = entry.latest_episode_activity or {}
        activity_season = series_context.positions.get(saved_activity.get('episode_id'), (None,))[0]
        stops_playback = (series_patch.season_statuses.get(activity_season) in ('paused', 'dropped', 'planning')
                          or 'status' in fields and entry.status != 'watching')
        if stops_playback:
            entry.latest_episode_activity = None
            playback_edited = bool(saved_activity)
        elif (observed_endpoint and observed_endpoint not in removed_watched_ids and not season_completion_action
                and (series_patch.action == 'episode' or scoped_progress
                     or series_patch.action == 'position' and entry.status == 'watching')):
            playback_edited = remember_episode(entry, observed_endpoint, datetime.now(timezone.utc), completed=True)
        elif saved_activity.get('episode_id') in removed_watched_ids:
            entry.latest_episode_activity = None
            playback_edited = bool(saved_activity)
        elif series_patch.season_statuses or series_patch.action == 'resume_season':
            number = (series_patch.season_number if series_patch.action == 'resume_season' else
                      next((number for number, state in series_patch.season_statuses.items() if state == 'watching'), None))
            members = [episode for episode in series_context.released
                       if series_context.positions[episode.id][0] == number]
            target = next((episode for episode in members if episode.id not in series_context.watched),
                          members[0] if members else None)
            if target:
                playback_edited = remember_episode(entry, target.id, datetime.now(timezone.utc))
    if not has_active_playback(entry) and (
            previous != entry.status or was_new_entry or body.status is not None or playback_edited
            or series_patch and series_patch.season_statuses):
        from core.stream_actions import queue_local_dismissals
        await queue_local_dismissals(db, viewer.id, media)
    # Mirror the effective value into the existing provider-facing rating rows.
    score = effective_score(entry.rating_mode, entry.manual_score, entry.season_scores)
    if score is not None and not deleting_season:
        from core.web_push import resolve_rating_prompts
        await resolve_rating_prompts(db, user_id=viewer.id, media_id=media_id)
    scores = {None: score, **{int(k): v for k, v in entry.season_scores.items()}}
    for season, value in scores.items():
        row = (await db.execute(select(Rating).where(Rating.user_id == viewer.id, Rating.media_id == media_id, Rating.season_number == season, Rating.episode_order.is_(None)))).scalar_one_or_none()
        if value is None:
            if row:
                await db.delete(row)
        elif row:
            if row.rating != value:
                row.rating, row.rated_at = value, datetime.now(timezone.utc).replace(tzinfo=None)
        else:
            db.add(Rating(user_id=viewer.id, media_id=media_id, season_number=season, rating=value))
    for number, value in alternate_scores.items():
        row = await db.scalar(select(Rating).where(Rating.user_id == viewer.id, Rating.media_id == media_id,
            Rating.season_number == number, Rating.episode_order == series_context.order))
        old_alternate_scores[number] = row.rating if row else None
        if value is None:
            if row:
                await db.delete(row)
        elif row:
            if row.rating != value:
                row.rating, row.rated_at = value, datetime.now(timezone.utc).replace(tzinfo=None)
        else:
            db.add(Rating(user_id=viewer.id, media_id=media_id, season_number=number, rating=value,
                          episode_order=series_context.order))
    changed_dates = {name for name, before, after in (
        ('start_date', old_start_date, entry.start_date), ('finish_date', old_finish_date, entry.finish_date),
    ) if name in fields and before != after}
    if changed_dates:
        from core.streaming_activity import reschedule_date_activity
        await reschedule_date_activity(db, viewer.id, media_id, start_date=entry.start_date,
                                       finish_date=entry.finish_date, changed=changed_dates, status=entry.status)
    progress_changed = entry.progress != old_progress or bool(added_watched_ids or removed_watched_ids)
    bulk_watch = None
    if media.media_type == MediaType.series and added_watched_ids and not episode_change and not scoped_progress and (
            completing_series or body.mark_released_watched or body.progress is not None or
            (series_patch and series_patch.action in ('position', 'through_season', 'catch_up', 'complete_previous'))):
        positions = series_context.positions if series_context else {}
        season_numbers = {positions.get(episode.id, (episode.season_number,))[0]
                          for episode in marking if episode.id in added_watched_ids}
        if len(season_numbers) > 1:
            series_finish_season = None
            if finish_intent and series_context and series_context.released:
                number = positions[series_context.released[-1].id][0]
                if not any(edit.season_number == number and 'completion_date' in edit.model_fields_set
                           for edit in series_patch.seasons):
                    series_finish_season = number
            watch_day = body.finish_date if finish_intent else series_patch.watch_date if series_patch else None
            bulk_watch = BulkWatch(datetime.now(timezone.utc).replace(tzinfo=None), watch_day or today,
                                  added_watched_ids, observed_endpoint, series_finish_season)
    introductory_completion = media.media_type == MediaType.series and old_progress == 0 and entry.status == 'completed'
    if not deleting_season and old_score != score and score is None:
        from core.activity import clear_recent_rating_activity
        await clear_recent_rating_activity(db, user_id=viewer.id, media_id=media_id)
    if not deleting_season and (previous != entry.status or old_score != score or progress_changed):
        from core.activity import record_daily_activity, record_progress_activity, series_activity_details, suppress_initial_import_rating
        status_changed = previous != entry.status
        if status_changed:
            entry.initial_import_completed_at = None
        rating_changed = old_score != score and (status_changed or not suppress_initial_import_rating(entry))
        activity_status_changed = status_changed and (not series_patch or series_patch.action != 'complete_previous')
        if media.media_type == MediaType.series and progress_changed and not introductory_completion:
            await record_progress_activity(db, user_id=viewer.id, media=media,
                previous_progress=old_progress, progress=entry.progress, status=entry.status, score=score,
                status_changed=activity_status_changed and 'status' in fields, rating_changed=rating_changed,
                previous_status=previous, first_watching=old_start_date is None and previous != 'watching',
                previous_score=old_score, previous_watched_ids=watched, watched_ids=desired, season_actions=False,
                watch_batch=bulk_watch.key if bulk_watch else None)
        elif not introductory_completion and (status_changed or not suppress_initial_import_rating(entry)):
            position, finished = await series_activity_details(db, media, entry.progress, user_id=viewer.id)
            await record_daily_activity(db, user_id=viewer.id, media_id=media_id, media=media, status=entry.status, score=score,
                progress=entry.progress if media.media_type == MediaType.series else None,
                position=position, status_changed=activity_status_changed, rating_changed=rating_changed,
                previous_status=previous, first_watching=old_start_date is None and previous != 'watching',
                previous_score=old_score, season_actions=media.media_type != MediaType.series)
    if series_context:
        date_edits = [edit for edit in series_patch.seasons
                      if {'start_date', 'completion_date'} & edit.model_fields_set]
        if finish_intent and series_context.released:
            from core.series_editor import SeasonEdit
            number = series_context.positions[series_context.released[-1].id][0]
            if not any(edit.season_number == number and 'completion_date' in edit.model_fields_set for edit in date_edits):
                members = next(eps for sn, eps, _ in series_context.groups if sn == number)
                date_edits.append(SeasonEdit(season_number=number, membership=membership_key(members), completion_date=entry.finish_date,
                    completion_preset=entry.status == 'completed' and old_progress == 0))
        from core.season_activity import season_target
        from core.series_editor import intent_date_edits
        intent_context = SeriesEditorContext(series_context.data, series_context.positions,
            desired_editor if desired_editor is not None else series_context.watched, entry.season_cursor,
            release=series_context.release, manual_completions=entry.manual_season_completions,
            season_statuses=entry.season_list_statuses)
        number = series_context.positions[observed_endpoint][0] if observed_endpoint else season_target(intent_context)[0]
        if series_patch.action == 'position' and not date_endpoints:
            number = series_patch.season_number or number
        if completing_series and not observed_endpoint and series_context.released:
            number = series_context.positions[series_context.released[-1].id][0]
        full_season = next((bool(total and len(eps) == total and all(ep.id in intent_context.watched for ep in eps))
                            for sn, eps, total in series_context.groups if sn == number), False)
        date_edits = await intent_date_edits(db, media_id, viewer.id, series_context, date_edits, number=number,
            start=(bool(added_watched_ids) and not completing_series) or (body.status == 'watching' and previous != 'watching')
                or (series_patch.action == 'position' and entry.status == 'watching' and
                    series_patch.season_number is not None and series_patch.season_number > (previous_season_number or 1)),
            finish=full_season and (bool(added_watched_ids) or completing_series),
            day=date_endpoints.get(observed_endpoint) or series_patch.watch_date or today)
        for sn, members, expected in series_context.groups:
            if sn == number or sn not in progress_endpoints:
                continue
            date_edits = await intent_date_edits(db, media_id, viewer.id, series_context, date_edits, number=sn,
                start=not completing_series, finish=len(members) == (expected or len(members))
                and all(ep.id in desired_editor for ep in members),
                day=series_patch.watch_date or today)
        await db.flush()
        if desired_editor is not None or date_edits or series_start_override is not None or series_patch.season_statuses:
            hint = None
            if entry.status == 'completed' and old_progress == 0 and entry.finish_date:
                hint = (entry.finish_date, 'series' if entry.finish_date_source == 'series' else 'inferred')
            from core.season_completion import reconcile
            await reconcile(db, viewer.id, media_id, groups_data=series_context.data, edits=date_edits,
                            series_hint=hint, series_start_override=series_start_override, bulk_watch=bulk_watch)
            if deleting_season:
                from core.season_activity import clear_season_activity
                await clear_season_activity(db, user_id=viewer.id, media_id=media_id,
                    order=series_context.order, number=series_patch.season_number)
            if 'start_date' not in fields and any('start_date' in edit.model_fields_set and not edit.start_preset for edit in date_edits) and old_start_date != entry.start_date:
                from core.streaming_activity import reschedule_date_activity
                await reschedule_date_activity(db, viewer.id, media_id, start_date=entry.start_date,
                    finish_date=entry.finish_date, changed={'start_date'}, status=entry.status)
        series_context = intent_context
        series_summary = await editor_summary(db, media, viewer.id, intent_context)
    elif media.media_type == MediaType.series and (series_start_override is not None or progress_changed or entry.status == 'completed'):
        from core.season_completion import reconcile
        await db.flush()
        await reconcile(db, viewer.id, media_id, series_start_override=series_start_override, bulk_watch=bulk_watch)
    if media.media_type == MediaType.series and not deleting_season:
        from core.activity import suppress_initial_import_rating
        from core.season_activity import record_season_activity, season_target
        season_changes = {int(number): (old_season_scores.get(str(number)) or None, value or None)
                          for number, value in entry.season_scores.items()
                          if (old_season_scores.get(str(number)) or None) != (value or None)}
        from core.web_push import resolve_rating_prompts
        for number, (_, value) in season_changes.items():
            if value:
                await resolve_rating_prompts(db, user_id=viewer.id, media_id=media_id, season_number=number)
        for number, value in alternate_scores.items():
            if value:
                await resolve_rating_prompts(db, user_id=viewer.id, media_id=media_id,
                    season_number=number, episode_order=series_context.order)
        season_changes.update({int(number): (value, None) for number, value in old_season_scores.items()
                               if str(number) not in entry.season_scores and value})
        if series_context and series_context.order != 'tmdb:aired':
            season_changes = {number: (old_alternate_scores.get(number), value)
                              for number, value in alternate_scores.items()
                              if old_alternate_scores.get(number) != value}
        quiet_rating = previous == entry.status and suppress_initial_import_rating(entry)
        advanced = False
        if series_context and not added_watched_ids and series_patch.action in ('position', 'episode'):
            number, partial = season_target(series_context)
            advanced = bool(number and number > (previous_season_number or 1) and
                (partial or series_patch.action == 'position' and entry.season_cursor))
        handled = await record_season_activity(db, user_id=viewer.id, media=media, status=entry.status, score=score,
            season_advanced=advanced,
            status_changed=previous != entry.status and (not series_patch or series_patch.action != 'complete_previous'),
            explicit_status='status' in fields, previous_status=previous,
            rating_changed=old_score != score and not quiet_rating and not (season_changes and entry.rating_mode == 'average'), previous_score=old_score,
            season_changes={} if quiet_rating else season_changes, context=series_context, new_entry=was_new_entry)
        if not handled:
            from core.activity import record_daily_activity
            await record_daily_activity(db, user_id=viewer.id, media_id=media_id, status=entry.status, score=score,
                status_changed=previous != entry.status, previous_status=previous,
                first_watching='status' in fields and previous != 'watching',
                rating_changed=old_score != score and not quiet_rating, previous_score=old_score)
    changed_ratings = {}
    removed_ratings = set()
    before_scores = {None: old_score, **{int(k): v for k, v in old_season_scores.items()}}
    for season in set(before_scores) | set(scores):
        before, after = before_scores.get(season) or None, scores.get(season) or None
        if before == after:
            continue
        key = (media_id, season)
        if after is None:
            removed_ratings.add(key)
        else:
            changed_ratings[key] = after
    await db.flush()
    if not deleting_season and has_active_playback(entry) and (
            playback_edited or previous != entry.status or entry.progress != old_progress
            or series_patch and (series_patch.season_statuses or series_patch.action == 'resume_season')):
        # A manual start or episode-progress edit needs a current resume row on
        # approved playback connections. The local outbound job dispatches the
        # durable action immediately after this transaction commits.
        from core.stream_actions import queue_restorations
        await queue_restorations(db, viewer.id, media)
    changed_watch_ids = added_watched_ids | removed_watched_ids
    queued_watch_intent_ids = []
    if changed_watch_ids:
        # Persist the Nuvio/Stremio delivery intent in the same transaction as
        # the canonical WatchEvent edit. The background dispatcher may retry,
        # but process shutdown after this commit cannot lose the write.
        from core.watch_intents import queue_watch_intents
        from models.watch_intent import WatchIntent
        await queue_watch_intents(db, viewer.id, changed_watch_ids)
        queued_watch_intent_ids = (await db.execute(select(WatchIntent.id).where(
            WatchIntent.user_id == viewer.id,
            WatchIntent.media_id.in_(changed_watch_ids),
            WatchIntent.state == 'pending',
        ))).scalars().all()
    pending_stream_actions = (await db.execute(select(StreamAction.id, StreamAction.connection_id, StreamAction.action).where(
        StreamAction.user_id == viewer.id,
        StreamAction.media_id == media_id,
        StreamAction.state == "pending",
    ))).all()
    from core.tracking_delivery import create_tracking_delivery_job
    job = await create_tracking_delivery_job(db, user_id=viewer.id, media_id=media_id, changes={
        "watched_media_ids": sorted(added_watched_ids),
        "removed_watched_media_ids": sorted(removed_watched_ids),
        "status_changed": previous != entry.status,
        "progress_changed": entry.progress != old_progress,
        "stream_actions": [{"id": action_id, "connection_id": connection_id, "action": action}
                           for action_id, connection_id, action in pending_stream_actions],
        "watch_intents": [{"id": intent_id} for intent_id in queued_watch_intent_ids],
        "ratings": [{"media_id": mid, "season_number": season, "score": value}
                    for (mid, season), value in changed_ratings.items()],
        "removed_ratings": [{"media_id": mid, "season_number": season}
                             for mid, season in sorted(removed_ratings, key=lambda item: (item[0], item[1] or -1))],
    })
    await db.commit()
    await db.refresh(entry)
    if job.state == "queued":
        from core.local_outbound import dispatch_local_tracking_delta
        background_tasks.add_task(
            dispatch_local_tracking_delta, viewer.id,
            added_watched_ids, changed_ratings, removed_ratings,
            delivery_job_id=job.id, removed_watched_ids=removed_watched_ids,
        )
    result = tracking_projection.entry_data(entry, media, True)
    if media.media_type == MediaType.series:
        dot, reason = await season_releases.media_availability_dot(db, viewer.id, media, entry.status)
        result['availability_dot'], result['availability_reason'] = dot, reason
    else:
        result['availability_dot'], result['availability_reason'] = False, None
    if media.media_type == MediaType.series and episodes:
        watched_episodes = [episode for episode in episodes if episode.id in desired]
        latest = watched_episodes[-1] if watched_episodes else None
        result["season_position"] = f"S{latest.season_number}E{latest.episode_number}" if latest else None
        result["released_episodes"] = len(episodes)
        result.update(tracking_projection.release_annotations(episodes, desired, entry.status))
    result["delivery_job_id"] = job.id
    if series_context:
        result['series_editor'] = series_summary
        result['finish_date_source'] = entry.finish_date_source
        latest = next((episode for episode in reversed(series_context.released) if episode.id in series_context.watched), None)
        if latest:
            season_number, episode_number = series_context.positions[latest.id]
            result['season_position'] = f'S{season_number}E{episode_number}'
    return result

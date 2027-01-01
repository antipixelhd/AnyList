# ruff: noqa
from ._shared import *

async def category_preferences(domain: Literal['game', 'screen'], db: CategoryDB, viewer: CategoryViewer, response: Response) -> CategoryPresentation:
    from core import list_categories
    response.headers['Cache-Control'] = 'private, no-store'
    counts = await list_categories.membership_counts(db, viewer.id) if domain == 'game' else None
    return await list_categories.read(db, viewer.id, domain=domain, counts=counts)

async def update_category_preferences(domain: Literal['game', 'screen'], body: CategoryPatch, db: CategoryDB, viewer: CategoryViewer, response: Response) -> CategoryPresentation:
    from core import list_categories
    response.headers['Cache-Control'] = 'private, no-store'
    return await list_categories.save(db, viewer.id, body, domain=domain)

async def remove_entry(media_id:int,confirmed:bool=False,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    if not confirmed:raise HTTPException(409,'Confirm deletion of all personal tracking data for this title')
    media=await db.get(Media,media_id)
    if not media or media.media_type not in (MediaType.movie,MediaType.series):raise HTTPException(404,'Title not found')
    await db.execute(select(User.id).where(User.id==viewer.id).with_for_update())
    ids={media_id};show_ids=set()
    if media.media_type==MediaType.series:
        terms=[]
        if media.tmdb_id:terms.append(Show.tmdb_id==media.tmdb_id)
        if media.tvdb_id:terms.append(Show.tvdb_id==media.tvdb_id)
        if terms:show_ids=set((await db.execute(select(Show.id).where(or_(*terms)))).scalars())
        if show_ids:ids.update((await db.execute(select(Media.id).where(Media.show_id.in_(show_ids)))).scalars())
    episodes=(await db.execute(select(Media).where(Media.id.in_(ids),Media.media_type==MediaType.episode))).scalars().all()
    for model in (WatchEvent,PlaybackProgress,PlaybackSession,Rating,TrackingActivity,SyncReview,TrackedEntry,MediaFavorite):
        await db.execute(delete(model).where(model.user_id==viewer.id,model.media_id.in_(ids)))
    if media.media_type == MediaType.series:
        from models.seasons import SeasonReconcileJob, SeasonTracking, SeriesSeason
        await db.execute(delete(SeasonTracking).where(SeasonTracking.user_id == viewer.id,
            SeasonTracking.season_id.in_(select(SeriesSeason.id).where(SeriesSeason.media_id == media_id))))
        await db.execute(delete(SeasonReconcileJob).where(SeasonReconcileJob.user_id == viewer.id,
            SeasonReconcileJob.media_id == media_id))
    from models.tracking import StreamAction
    await db.execute(delete(StreamAction).where(StreamAction.user_id==viewer.id,StreamAction.media_id.in_(ids)))
    await db.execute(delete(CloudAction).where(CloudAction.user_id==viewer.id,CloudAction.media_id.in_(ids)))
    await db.execute(delete(ListItem).where(ListItem.media_id.in_(ids),ListItem.list_id.in_(select(List.id).where(List.user_id==viewer.id))))
    if show_ids:await db.execute(delete(ShowRewatch).where(ShowRewatch.user_id==viewer.id,ShowRewatch.show_id.in_(show_ids)))
    settings=(await db.execute(select(UserSettings).where(UserSettings.user_id==viewer.id))).scalar_one_or_none()
    if settings:
        settings.dropped_movies=[i for i in (settings.dropped_movies or []) if i not in ids]
        settings.dropped_shows=[i for i in (settings.dropped_shows or []) if i not in show_ids]
        settings.next_up_hidden_shows=[i for i in (settings.next_up_hidden_shows or []) if i not in show_ids]
    baselines=(await db.execute(select(StreamBaseline).where(StreamBaseline.user_id==viewer.id))).scalars()
    for baseline in baselines:
        snapshot=dict(baseline.snapshot)
        mapping=snapshot.get('mappings',{})
        snapshot['progress']={key:row for key,row in snapshot.get('progress',{}).items() if not (mapping.get(key)==media.tmdb_id and row.get('content_type')==media.media_type.value)}
        snapshot['resume']={key:row for key,row in snapshot.get('resume',{}).items() if not (mapping.get(key)==media.tmdb_id and row.get('content_type')==media.media_type.value)}
        records = dict(snapshot.get('records', {}))
        removed_keys = set()
        for category in ('watched', 'progress'):
            rows = records.get(category, [])
            removed_keys.update(str(row.get('content_id')) for row in rows
                if mapping.get(str(row.get('content_id'))) == media.tmdb_id and row.get('content_type') == media.media_type.value)
            records[category] = [row for row in rows if str(row.get('content_id')) not in removed_keys]
        if records:
            snapshot['records'] = records
        snapshot['watched'] = [key for key in snapshot.get('watched', [])
            if not any(key.startswith(content_id + ':') for content_id in removed_keys)]
        baseline.snapshot=snapshot
    marker=(await db.execute(select(TrackingDeletion).where(TrackingDeletion.user_id==viewer.id,TrackingDeletion.media_id==media_id))).scalar_one_or_none()
    if not marker:marker=TrackingDeletion(user_id=viewer.id,media_id=media_id);db.add(marker)
    marker.deleted_at=datetime.utcnow()
    from core.stream_actions import queue_resets
    from core.cloud_actions import queue_cloud_resets
    pending=await queue_resets(db,viewer.id,media,marker.deleted_at)
    pending.extend(await queue_cloud_resets(db,viewer.id,media,episodes))
    marker.pending_connections=list(pending)
    if pending:db.add(SyncReview(user_id=viewer.id,media_id=media_id,kind='outbound_pending',message='Local tracking data was deleted. Connected-service resets are pending; streaming-library membership is preserved.'))
    await db.commit()
    return {'deleted':True,'pending_connections':len(pending),'library_preserved':True}

async def import_history(db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    from core.tracking_import import import_tracking_history
    return {'added':await import_tracking_history(db,viewer.id,initial_import=True)}

async def preferences(db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    row=await db.get(TrackingPreferences,viewer.id)
    from models.users import UserSettings
    settings=await db.scalar(select(UserSettings).where(UserSettings.user_id == viewer.id))
    from core.viewer_preferences import preference_data
    return preference_data(row, settings)

async def set_preferences(body: PreferencePatch, background_tasks: BackgroundTasks,
                          db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from sqlalchemy.dialects.postgresql import JSONB, insert
    from core.game_browse_policy import AI_KEYWORDS
    from models.users import UserSettings

    json_fields = {'show_list_counts','include_rereleases','hide_erotic_games','watch_state_sync',
        'auto_approve_uncertain_resume',*AI_KEYWORDS}
    changes = body.model_dump(exclude_unset=True)
    for name, value in changes.items():
        if value is None:
            raise HTTPException(422, f'{name} cannot be null')
    json_changes = {name:value for name,value in changes.items() if name in json_fields}
    approve_resume = changes.get('auto_approve_uncertain_resume') is True
    if 'auto_approve_uncertain_resume' in changes:
        await db.execute(select(User.id).where(User.id == viewer.id).with_for_update())
    if json_changes:
        from sqlalchemy import case, cast, func
        statement = insert(UserSettings).values(user_id=viewer.id, preferences=json_changes)
        current = case((func.jsonb_typeof(UserSettings.preferences)=='object', UserSettings.preferences),
            else_=cast({}, JSONB))
        await db.execute(statement.on_conflict_do_update(index_elements=[UserSettings.user_id], set_={
            'preferences': current.op('||')(statement.excluded.preferences),
        }))
    tracking_changes = {name:value for name,value in changes.items() if name not in json_fields}
    if tracking_changes:
        row = await db.get(TrackingPreferences,viewer.id)
        old_retention = row.low_priority_retention_days if row else 7
        if tracking_changes.get('low_priority_retention_days', old_retention) > old_retention:
            from core.notification_feed import retire_expired_reviews
            await retire_expired_reviews(db, viewer.id, old_retention)
        if row is None:
            row = TrackingPreferences(user_id=viewer.id)
            db.add(row)
        for name,value in tracking_changes.items():
            setattr(row,name,value)
    if approve_resume:
        from core.stream_actions import resolve_nuvio_resume_review
        reviews = (await db.execute(select(SyncReview).where(SyncReview.user_id == viewer.id,
            SyncReview.kind == 'resume_conflict', SyncReview.state == 'pending').order_by(SyncReview.id.desc()))).scalars().all()
        for review in reviews:
            await resolve_nuvio_resume_review(db, review, approve=True)
        if reviews:
            from core.local_outbound import dispatch_queued_tracking_actions
            background_tasks.add_task(dispatch_queued_tracking_actions, viewer.id)
    await db.commit()
    return await preferences(db,viewer)

async def upcoming_seasons(db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.season_releases import upcoming_seasons_for_user

    results = await upcoming_seasons_for_user(db, viewer.id)
    if not await anime_is_visible(db):
        results = [item for item in results if not item.get('is_anime')]
    return {'results': results}

def group_outbound_delivery(stream_actions, cloud_actions, review_rows, markers, connection_names,
                            library_actions=(), watch_intents=()):
    """Project unresolved per-service actions as one card per title."""
    by_media={}
    def add(media_id:int,title:str,poster:str|None,key:str,connection:str,state:str,attempts:int,error:str|None):
        group=by_media.setdefault(media_id,{'media_id':media_id,'title':title,'poster':poster,'_deliveries':{}})
        delivery=group['_deliveries'].get(key)
        if delivery:
            delivery['state']='conflict' if 'conflict' in (delivery['state'],state) else 'pending'
            delivery['attempts']=max(delivery['attempts'],attempts)
            if error:delivery['error']=error
        else:
            group['_deliveries'][key]={'connection':connection,'state':state,'attempts':attempts,'error':error}
    for action,media,connection in stream_actions:
        add(media.id,media.title,media.poster_path,f'connection:{connection.id}',connection.name,
            action.state,action.attempts,action.last_error)
    for action,media in cloud_actions:
        add(media.id,media.title,media.poster_path,action.provider,action.provider.title(),
            action.state,action.attempts,action.last_error)
    for delivery,media,connection in library_actions:
        add(media.id,media.title,media.poster_path,f'library:{connection.id}',
            f'{connection.name} · Library',delivery.state,delivery.attempts,delivery.last_error)
    for intent,media,connection in watch_intents:
        add(media.id,media.title,media.poster_path,f'connection:{connection.id}',connection.name,
            intent.state,intent.attempts,intent.last_error)
    for review,media in review_rows:
        marker=markers.get(review.media_id)
        if review.state!='pending' or not marker or not marker.pending_connections:continue
        by_media.setdefault(review.media_id,{'media_id':review.media_id,
            'title':media.title if media else 'Deleted entry','poster':media.poster_path if media else None,'_deliveries':{}})
    for media_id,marker in markers.items():
        group=by_media.get(media_id)
        if not group:continue
        for key in marker.pending_connections:
            if key in group['_deliveries']:continue
            connection=connection_names.get(int(key.split(':',1)[1]),'Connected service') if key.startswith('connection:') else key.title()
            add(media_id,group['title'],group['poster'],key,connection,'pending',0,None)
    outbound=[]
    for group in by_media.values():
        deliveries=list(group.pop('_deliveries').values())
        if not deliveries:continue
        group['deliveries']=deliveries
        group['state']='conflict' if any(item['state']=='conflict' for item in deliveries) else 'pending'
        outbound.append(group)
    return outbound

async def notifications(db: CategoryDB, viewer: CategoryViewer, response: Response) -> dict:
    from core.notification_feed import NotificationSources, notification_feed, notification_source_columns

    response.headers['Cache-Control'] = 'private, no-store'
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    prefs, *sources = (await db.execute(select(TrackingPreferences, *notification_source_columns(viewer.id, now))
        .select_from(User).outerjoin(TrackingPreferences, TrackingPreferences.user_id == User.id)
        .where(User.id == viewer.id))).one()
    return await notification_feed(db, viewer.id, prefs, sources=NotificationSources(*sources), now=now)

async def recent_events(db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    prefs=await db.get(TrackingPreferences,viewer.id)
    retention=prefs.low_priority_retention_days if prefs else 7
    cutoff=datetime.utcnow()-timedelta(days=retention)
    expiring=(await db.execute(select(SyncReview).where(SyncReview.user_id==viewer.id,SyncReview.dismissed_at.is_(None),
        SyncReview.state!='pending',SyncReview.created_at<cutoff))).scalars().all()
    for review in expiring:
        if review_priority(review)=='low':review.dismissed_at=datetime.utcnow()
    query=select(SyncReview,Media).outerjoin(Media,Media.id==SyncReview.media_id).where(
        SyncReview.user_id==viewer.id,SyncReview.dismissed_at.is_(None)).order_by(SyncReview.created_at.desc(),SyncReview.id.desc()).limit(100)
    rows=(await db.execute(query)).all()
    if prefs and not prefs.low_priority_notifications:
        rows=[row for row in rows if review_priority(row[0])!='low' or row[0].state=='pending']
    # A direct local edit is already understood by the user. Its delivery can
    # still need attention, but that belongs to the operational connection
    # queue rather than the provider-change review inbox.
    outbound_review_rows=[row for row in rows if row[0].kind=='outbound_pending' and row[0].state=='pending']
    rows=[row for row in rows if row[0].kind!='outbound_pending']
    from core.stream_actions import NUVIO_RESUME_REVIEW_ERROR
    actions=(await db.execute(select(StreamAction,Media,MediaServerConnection).join(Media,Media.id==StreamAction.media_id)
        .join(MediaServerConnection,MediaServerConnection.id==StreamAction.connection_id)
        .where(StreamAction.user_id==viewer.id,StreamAction.state.in_(['pending','conflict']))
        .where(or_(StreamAction.last_error.is_(None), StreamAction.last_error != NUVIO_RESUME_REVIEW_ERROR))
        .order_by(StreamAction.id).limit(100))).all()
    from models.watch_intent import WatchIntent
    watch_intents=(await db.execute(select(WatchIntent,Media,MediaServerConnection)
        .join(Media,Media.id==WatchIntent.media_id)
        .join(MediaServerConnection,MediaServerConnection.id==WatchIntent.connection_id)
        .where(WatchIntent.user_id==viewer.id,WatchIntent.state.in_(['pending','conflict']),
            MediaServerConnection.push_watched.is_(True))
        .order_by(WatchIntent.updated_at.desc(),WatchIntent.id.desc()).limit(100))).all()
    # Watch writes are keyed by canonical episode, while the operational queue
    # is organized by the title the owner tracks. Collapse all episode intents
    # for one show/provider into one series card.
    episode_show_ids={media.show_id for _,media,_ in watch_intents
        if media.media_type==MediaType.episode and media.show_id is not None}
    if episode_show_ids:
        shows=(await db.execute(select(Show).where(Show.id.in_(episode_show_ids)))).scalars().all()
        show_ids_by_id={show.id:show for show in shows}
        tmdb_ids={show.tmdb_id for show in shows if show.tmdb_id is not None}
        series_by_tmdb={}
        if tmdb_ids:
            tracked_series=(await db.execute(select(TrackedEntry,Media)
                .join(Media,Media.id==TrackedEntry.media_id)
                .where(TrackedEntry.user_id==viewer.id,Media.media_type==MediaType.series,
                    Media.tmdb_id.in_(tmdb_ids))
                .order_by(TrackedEntry.updated_at.desc(),TrackedEntry.id.desc()))).all()
            for _,series in tracked_series:
                series_by_tmdb.setdefault(series.tmdb_id,series)
        projected_watch_intents=[]
        for intent,media,connection in watch_intents:
            if media.media_type==MediaType.episode:
                show=show_ids_by_id.get(media.show_id)
                parent=series_by_tmdb.get(show.tmdb_id) if show else None
                if parent is not None:
                    projected_watch_intents.append((intent,parent,connection))
            else:
                projected_watch_intents.append((intent,media,connection))
        watch_intents=projected_watch_intents
    await db.commit()
    cloud_actions=(await db.execute(select(CloudAction,Media).join(Media,Media.id==CloudAction.media_id)
        .where(CloudAction.user_id==viewer.id,CloudAction.state.in_(['pending','conflict']))
        .order_by(CloudAction.id).limit(100))).all()
    from models.streaming_library import StreamingLibraryIntent, StreamingLibraryDelivery
    library_actions=(await db.execute(select(StreamingLibraryDelivery,Media,MediaServerConnection)
        .join(StreamingLibraryIntent,StreamingLibraryIntent.id==StreamingLibraryDelivery.intent_id)
        .join(Media,Media.id==StreamingLibraryIntent.media_id)
        .join(MediaServerConnection,MediaServerConnection.id==StreamingLibraryDelivery.connection_id)
        # A disabled collection push is not an outstanding delivery.  Keep the
        # persisted row so that enabling the connection can resume it, but do
        # not surface a retry/error for a destination the owner has disabled.
        .where(StreamingLibraryIntent.user_id==viewer.id,StreamingLibraryDelivery.state=='pending',
            MediaServerConnection.push_collection.is_(True))
        .order_by(StreamingLibraryDelivery.id).limit(100))).all()
    review_media_ids={review.media_id for review,_ in outbound_review_rows if review.media_id is not None}
    marker_media_ids=(review_media_ids|{media.id for _,media,_ in actions}|{media.id for _,media in cloud_actions}
        |{media.id for _,media,_ in watch_intents})
    markers={row.media_id:row for row in (await db.execute(select(TrackingDeletion).where(
        TrackingDeletion.user_id==viewer.id,TrackingDeletion.media_id.in_(marker_media_ids)))).scalars()} if marker_media_ids else {}
    connections=(await db.execute(select(MediaServerConnection.id,MediaServerConnection.name,MediaServerConnection.type).where(
        MediaServerConnection.user_id==viewer.id))).all()
    connection_names={row.id:row.name for row in connections}
    recent_jobs=(await db.execute(select(SyncJob).where(SyncJob.user_id==viewer.id)
        .order_by(SyncJob.updated_at.desc(),SyncJob.id.desc()).limit(200))).scalars().all()
    failure_events=connection_failure_events(recent_jobs,connection_names)
    from core.import_notifications import active_import_events
    import_events = await active_import_events(db, viewer.id, datetime.utcnow())
    outbound=group_outbound_delivery(actions,cloud_actions,outbound_review_rows,markers,connection_names,
        library_actions,watch_intents)
    from core.watch_removal_reviews import project_watch_reviews
    results = await project_watch_reviews(db, rows, await review_feed_data(db, viewer.id, rows),
        {row.id: row.type for row in connections})
    pending = sum(event['state'] == 'pending' for event in results) + len(failure_events) + len(import_events)
    return {'pending':pending,'outbound':outbound,'results':import_events+failure_events+results}

async def mark_events_seen(body: SeenReviews,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    rows=(await db.execute(select(SyncReview).where(SyncReview.user_id==viewer.id,SyncReview.id.in_(body.ids)))).scalars().all()
    now=datetime.utcnow()
    for row in rows:
        row.seen_at=now
        if row.state!='pending' and review_priority(row)=='low':row.dismissed_at=now
    await db.commit()
    return {'seen':len(rows)}

async def dismiss_event(event_id:int,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    row=(await db.execute(select(SyncReview).where(SyncReview.id==event_id,SyncReview.user_id==viewer.id))).scalar_one_or_none()
    if not row:raise HTTPException(404,'Event not found')
    season_notice = row.kind in {'new_season_release_date','new_season_release'}
    if row.state=='pending' and not season_notice:raise HTTPException(409,'Resolve this event before dismissing it')
    row.dismissed_at=datetime.utcnow()
    if season_notice and row.state=='pending':row.state='corrected'
    await db.commit()
    return {'dismissed':True}

async def provider_ignores(db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    rows=(await db.execute(select(ProviderIgnore).where(ProviderIgnore.user_id==viewer.id).order_by(ProviderIgnore.provider,ProviderIgnore.title))).scalars().all()
    return {'results':[{'id':r.id,'provider':r.provider,'external_key':r.external_key,'title':r.title,'created_at':r.created_at} for r in rows]}

async def remove_provider_ignore(ignore_id:int,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    result=await db.execute(delete(ProviderIgnore).where(ProviderIgnore.id==ignore_id,ProviderIgnore.user_id==viewer.id))
    if not result.rowcount:raise HTTPException(404,'Ignored item not found')
    await db.commit();return {'removed':True}

async def ignore_game_release_notifications(work_id: int, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.game_release_notifications import ignore_game_release_notifications as ignore
    await ignore(db, viewer.id, work_id)
    await db.commit()
    return {'ignored': True}

async def resolve_event(event_id:int,body:ReviewResolution,background_tasks:BackgroundTasks,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    await db.execute(select(User.id).where(User.id == viewer.id).with_for_update())
    event=(await db.execute(select(SyncReview).where(SyncReview.id==event_id,SyncReview.user_id==viewer.id).with_for_update())).scalar_one_or_none()
    if not event:raise HTTPException(404,'Event not found')
    if event.state!='pending':raise HTTPException(409,'This event has already been resolved')
    related = []
    if body.related_review_ids:
        from core.watch_removal_reviews import watch_removal_group
        group = watch_removal_group(event, await db.get(Media, event.media_id)) if event.media_id else None
        ids = set(body.related_review_ids)
        if group is None or event_id in ids or body.action not in {'confirm', 'keep'}:
            raise HTTPException(422, 'Choose one action for a group of watch removals')
        pairs = (await db.execute(select(SyncReview, Media).join(Media, Media.id == SyncReview.media_id)
            .where(SyncReview.user_id == viewer.id, SyncReview.id.in_(ids), SyncReview.state == 'pending')
            .order_by(SyncReview.id).with_for_update(of=SyncReview))).all()
        if len(pairs) != len(ids) or any(watch_removal_group(review, media) != group for review, media in pairs):
            raise HTTPException(409, 'These watch removals changed. Refresh the notifications and try again.')
        related = [review for review, _ in pairs]
    if event.kind == 'resume_conflict':
        if body.action not in {'confirm', 'keep'}:
            raise HTTPException(422, 'Choose one of the resume positions')
        from core.stream_actions import resolve_nuvio_resume_review
        await resolve_nuvio_resume_review(db, event, approve=body.action == 'confirm')
        await db.commit()
        from core.local_outbound import dispatch_queued_tracking_actions
        background_tasks.add_task(dispatch_queued_tracking_actions, viewer.id)
        return {'state': event.state}
    if event.provider == 'combined':
        # Older syncs could create a watch conflict from unchanged history.
        # Keeping it only closes the review. There is no provider edit to send.
        payload = event.payload or {}
        if (body.action == 'keep' and event.kind == 'watch_conflict'
                and payload.get('category') == 'watched state' and payload.get('observations') == []):
            event.state = 'corrected'
            await db.commit()
            return {'state': 'corrected'}
        from core.sync_reconciliation import resolve_category_review, deliver_category_review
        if await resolve_category_review(db, event, body.action):
            from core.watch_removal_reviews import watch_removal_sources
            state = 'confirmed' if body.action == 'confirm' else 'corrected'
            event.state = state
            for review in related:
                await resolve_category_review(db, review, body.action)
                review.state = state
            await db.commit()
            if body.action != 'keep' or not watch_removal_sources(event):
                background_tasks.add_task(deliver_category_review, viewer.id, event.media_id,
                    (event.payload or {}).get('category'), additional_media_ids=[review.media_id for review in related])
            return {'state': state}
    if event.kind in {'new_season_release_date','new_season_release'}:
        if event.kind != 'new_season_release' or body.action not in {'add_watching','add_planning'}:
            raise HTTPException(422,'Dismiss this season notice or choose a release action')
        from core.notification_feed import season_release_actions
        media = await db.get(Media, event.media_id) if event.media_id else None
        actions = await season_release_actions(db, viewer.id, [(event, media)])
        if body.action not in actions.get(event.id, []):
            raise HTTPException(409, 'This season action is no longer available. Refresh notifications and try again.')
        context = await series_editor_context(db, media, viewer.id)
        if context.order != 'tmdb:aired':
            raise HTTPException(409, 'The episode order changed. Refresh notifications and try again.')
        status = 'watching' if body.action == 'add_watching' else 'planning'
        patch = SeriesEditorPatch(order=context.order, revision=context.revision,
                                  season_statuses={event.season_number: status})
        event.state = 'confirmed'
        event.dismissed_at = datetime.utcnow()
        entry = await save_entry(media.id, EntryPatch(series_editor=patch), background_tasks, db, viewer)
        return {'state': event.state, 'season_entry': entry}
    dispatch_hidden_status = False
    if body.action in {'add_watching','add_planning'}:
        raise HTTPException(422,'Release actions are only available on a new season notice')
    if event.kind=='initial_import':
        if body.action!='confirm':raise HTTPException(422,'Confirm this summary before allowing outbound sync')
        baseline=await db.get(StreamBaseline,event.connection_id)
        if not baseline:raise HTTPException(409,'Import this connection again')
        baseline.approved=True
        dispatch_hidden_status = True
    elif event.kind=='initial_cloud_import':
        if body.action!='confirm':raise HTTPException(422,'Confirm this summary before allowing outbound sync')
        from models.tracking import CloudBaseline
        baseline=(await db.execute(select(CloudBaseline).where(
            CloudBaseline.user_id==viewer.id,CloudBaseline.provider==event.provider))).scalar_one_or_none()
        if not baseline:raise HTTPException(409,'Import this provider again')
        baseline.approved=True
    elif event.kind=='unmatched_import':
        external_key=(event.payload or {}).get('external_key')
        title=(event.payload or {}).get('title')
        if not event.provider or not external_key:raise HTTPException(409,'This unmatched import is incomplete; import the provider again')
        if body.action=='ignore':
            existing=(await db.execute(select(ProviderIgnore).where(
                ProviderIgnore.user_id==viewer.id,ProviderIgnore.provider==event.provider,
                ProviderIgnore.external_key==external_key))).scalar_one_or_none()
            if not existing:db.add(ProviderIgnore(user_id=viewer.id,provider=event.provider,external_key=external_key,title=title))
            event.state='corrected'
        elif body.action=='match':
            if body.media_id is None:raise HTTPException(422,'Choose a catalogue title')
            media=await db.get(Media,body.media_id)
            if not media or media.media_type not in (MediaType.movie,MediaType.series):raise HTTPException(404,'Catalogue title not found')
            existing=(await db.execute(select(ProviderMatch).where(
                ProviderMatch.user_id==viewer.id,ProviderMatch.provider==event.provider,
                ProviderMatch.external_key==external_key))).scalar_one_or_none()
            if existing:
                existing.media_id=media.id;existing.title=title
            else:
                db.add(ProviderMatch(user_id=viewer.id,provider=event.provider,external_key=external_key,media_id=media.id,title=title))
            event.media_id=media.id
            event.state='corrected'
        else:raise HTTPException(422,'Match this import or ignore it for this provider')
        await db.commit()
        return {'state':event.state}
    elif event.kind=='outbound_pending':
        raise HTTPException(409,'This operation requires the connection dispatcher; it cannot be marked successful manually')
    elif event.kind=='rating_conflict':
        if body.action=='change':raise HTTPException(422,'Use the title editor to choose a different rating')
        if event.proposed_score is None or (event.previous_score is None and event.provider != 'combined'):raise HTTPException(409,'This rating conflict is incomplete; import the provider again')
        if body.action=='confirm':
            entry=(await db.execute(select(TrackedEntry).where(
                TrackedEntry.user_id==viewer.id,TrackedEntry.media_id==event.media_id))).scalar_one_or_none()
            if entry:
                old_score=effective_score(entry.rating_mode,entry.manual_score,entry.season_scores)
                if event.season_number is None:
                    entry.manual_score=event.proposed_score
                    entry.rating_mode='manual'
                else:
                    entry.season_scores={**(entry.season_scores or {}),str(event.season_number):event.proposed_score}
                from core.activity import record_daily_activity, suppress_initial_import_rating
                new_score=effective_score(entry.rating_mode,entry.manual_score,entry.season_scores)
                if old_score != new_score and not suppress_initial_import_rating(entry):
                    await record_daily_activity(db,user_id=viewer.id,media_id=entry.media_id,media=await db.get(Media,entry.media_id),status=entry.status,
                        score=new_score,rating_changed=True,previous_score=old_score)
            rating_query=select(Rating).where(Rating.user_id==viewer.id,Rating.media_id==event.media_id,
                Rating.episode_order.is_(None))
            rating_query=rating_query.where(Rating.season_number.is_(None)) if event.season_number is None else rating_query.where(Rating.season_number==event.season_number)
            rating=(await db.execute(rating_query)).scalar_one_or_none()
            if rating:
                rating.rating=event.proposed_score
                rating.rated_at=datetime.now(timezone.utc).replace(tzinfo=None)
            else:
                db.add(Rating(user_id=viewer.id,media_id=event.media_id,season_number=event.season_number,
                    rating=event.proposed_score,rated_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    elif event.kind=='deletion_conflict':
        if body.action=='change':raise HTTPException(422,'Retry deletion or keep the remote history')
        from models.tracking import StreamAction
        actions=(await db.execute(select(StreamAction).where(StreamAction.user_id==viewer.id,
            StreamAction.connection_id==event.connection_id,StreamAction.media_id==event.media_id,
            StreamAction.action=='reset',StreamAction.state=='conflict'))).scalars().all()
        for action in actions:
            action.last_error=None
            if body.action=='confirm':
                action.payload={**action.payload,'deleted_at':datetime.now(timezone.utc).isoformat()}
                action.state='pending'
            else:
                action.state='cancelled';action.payload={}
        if body.action=='keep':
            marker=(await db.execute(select(TrackingDeletion).where(TrackingDeletion.user_id==viewer.id,TrackingDeletion.media_id==event.media_id))).scalar_one_or_none()
            if marker:marker.pending_connections=[p for p in marker.pending_connections if p!=f'connection:{event.connection_id}']
            pending=(await db.execute(select(SyncReview).where(SyncReview.user_id==viewer.id,SyncReview.media_id==event.media_id,SyncReview.kind=='outbound_pending'))).scalars().all()
            if marker and not marker.pending_connections:
                for review in pending:review.state='corrected'
    elif event.kind=='cloud_conflict':
        entry=(await db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id==viewer.id,TrackedEntry.media_id==event.media_id))).scalar_one_or_none()
        if not entry:raise HTTPException(409,'The tracked entry no longer exists')
        prior_status, prior_start_date = entry.status, entry.start_date
        if body.action not in {'confirm','keep','change'}:raise HTTPException(422,'Resolve or keep this imported history')
        status_changed = False
        status_resolution = False
        if body.action!='keep':
            changes=(event.payload or {}).get('changes') or []
            for change in changes:
                field=change.get('field');value=change.get('proposed')
                if field=='status':
                    entry.status=body.status.value if body.action=='change' and body.status else value
                    status_resolution = True
                elif field=='start_date':entry.start_date=date.fromisoformat(value) if value else None
                elif field=='finish_date':entry.finish_date=date.fromisoformat(value) if value else None
                elif field=='progress' and value is not None:entry.progress=max(0,int(value))
            if body.action=='change' and body.status:
                entry.status=body.status.value
                status_resolution = True
            status_changed = entry.status != prior_status
            media=await db.get(Media, entry.media_id)
            if media.media_type == MediaType.movie:
                entry.progress=1 if entry.status=='completed' else 0
            if status_changed:mark_status_change(entry,'local')
            if status_resolution and entry.status in {'planning','paused','dropped','completed'}:
                from core.stream_actions import queue_local_dismissals
                await queue_local_dismissals(db, viewer.id, media)
                dispatch_hidden_status = True
            elif status_resolution and entry.status == 'watching':
                from core.stream_actions import queue_restorations
                await queue_restorations(db, viewer.id, media)
                dispatch_hidden_status = True
            from core.activity import record_daily_activity, series_activity_details
            position, finished = await series_activity_details(db, media, entry.progress, user_id=viewer.id)
            await record_daily_activity(db,user_id=viewer.id,media_id=entry.media_id,media=media,explicit_status=True,status=entry.status,
                score=effective_score(entry.rating_mode,entry.manual_score,entry.season_scores),
                progress=entry.progress,position=position,finished_seasons=finished,status_changed=status_changed,
                previous_status=prior_status,first_watching=prior_start_date is None and prior_status!='watching')
        if body.action=='keep' and entry.status in {'planning','paused','dropped','completed'}:
            media=await db.get(Media, entry.media_id)
            mark_status_change(entry, 'local')
            from core.stream_actions import queue_local_dismissals
            await queue_local_dismissals(db, viewer.id, media)
            dispatch_hidden_status = True
    else:
        entry=(await db.execute(select(TrackedEntry).where(TrackedEntry.user_id==viewer.id,TrackedEntry.media_id==event.media_id))).scalar_one_or_none()
        if not entry:raise HTTPException(409,'The tracked entry no longer exists')
        prior_status, prior_start_date = entry.status, entry.start_date
        status=body.status.value if body.action=='change' and body.status else event.previous_status if body.action=='keep' else event.proposed_status
        if not status:raise HTTPException(422,'Choose a status')
        entry.status=status
        media=await db.get(Media, entry.media_id)
        if media.media_type == MediaType.movie:
            entry.progress=1 if status=='completed' else 0
        mark_status_change(entry,'local')
        if entry.status in {'planning','paused','dropped','completed'}:
            if (event.kind == 'playback_removed' and body.action == 'confirm'
                    and event.connection_id):
                source = await db.get(MediaServerConnection, event.connection_id)
                if source:
                    from core.stream_actions import queue_dismissals
                    await queue_dismissals(db, source, media)
                else:
                    from core.stream_actions import queue_local_dismissals
                    await queue_local_dismissals(db, viewer.id, media)
            else:
                from core.stream_actions import queue_local_dismissals
                await queue_local_dismissals(db, viewer.id, media)
            dispatch_hidden_status = True
        if status=='watching':
            from core.stream_actions import queue_restorations
            await queue_restorations(db,viewer.id,await db.get(Media,entry.media_id))
            dispatch_hidden_status = True
        from core.activity import record_daily_activity
        await record_daily_activity(db,user_id=viewer.id,media_id=entry.media_id,media=media,explicit_status=True,status=status,
            score=effective_score(entry.rating_mode,entry.manual_score,entry.season_scores),status_changed=True,
            previous_status=prior_status,first_watching=prior_start_date is None and prior_status!='watching')
        if (event.kind in {'playback_removed','conflict'} and body.action in {'confirm','change'}
                and entry.status in {'planning','paused','dropped','completed'}):
            # Provider-inferred removals are applied locally before review.
            # Confirmation still needs to release their queued outbound work.
            dispatch_hidden_status = True
    if event.provider == 'combined' and event.kind == 'rating_conflict' and body.action == 'keep':
        kept = (await db.execute(select(Rating).where(Rating.user_id == viewer.id,
            Rating.media_id == event.media_id, Rating.season_number == event.season_number,
            Rating.episode_order.is_(None)))).scalar_one_or_none()
        if kept:
            kept.rated_at = datetime.utcnow()
    event.state='confirmed' if body.action=='confirm' else 'corrected'
    await db.commit()
    if event.provider == 'combined' and event.kind == 'rating_conflict':
        from core.local_outbound import dispatch_local_tracking_delta
        score = event.proposed_score if body.action == 'confirm' else event.previous_score
        key = (event.media_id, event.season_number)
        background_tasks.add_task(dispatch_local_tracking_delta, viewer.id, set(),
                                  {key: score} if score is not None else {},
                                  {key} if score is None else set())
    if dispatch_hidden_status:
        from core.local_outbound import dispatch_queued_tracking_actions
        background_tasks.add_task(dispatch_queued_tracking_actions, viewer.id)
    return {'state':event.state}

async def person_header(username: str, db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.tracking_access import profile_header
    user, owner = await profile_access(db, username, viewer)
    return await profile_header(db, user, owner, viewer)

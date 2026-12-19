"""Tracked lists are independent of connected streaming-library membership."""
from core.api_roles import reader
from core.profile_images import background_url as profile_background_url
import asyncio
from core.catalog_search import browse_result_filters, result_filter_values, result_filters
from core.discovery_policy import screen_thresholds
from core.contributor_browse import StaffJob
from core import settings_store, season_releases, tracking_projection
import base64
import binascii
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, delete, or_, func, case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, undefer

from db import get_db
from dependencies import get_current_user, get_current_user_or_api_key, get_tracking_write_user, get_optional_user, get_optional_user_or_api_key, invalid_session, oauth2_scheme, oauth2_scheme_optional, strict_session_claims, _work_user
from core.tracking_rules import TrackingStatus, normalize_score, effective_score, default_dates
from core.status_provenance import mark_status_change
from core.series_editor import SeriesEditorContext, SeriesEditorPatch, editor_context as series_editor_context, editor_summary
from core.season_completion import BulkWatch, membership_key
from core.episode_release import EpisodeRelease
from models import Media, User, UserSettings, UserProfileData, Follow, Rating, Show, WatchEvent, Collection, CollectionFile, PlaybackProgress, PlaybackSession, MediaServerConnection, List, ListItem, ShowRewatch
from models.base import MediaType, PrivacyLevel
from models.tracking import MediaFavorite, TrackedEntry, TrackingActivity, TrackingDeliveryJob, TrackingDeletion, TrackingPreferences, SyncReview, StreamBaseline, ProviderIgnore, ProviderMatch, StreamAction, CloudAction
from models.sync import SyncJob
from schemas_list_categories import CategoryPatch, CategoryPresentation
from schemas_statistics import MediaScope, OverviewResponse, StudioDetail, PersonDetail, StatisticsRefresh
from schemas_contributors import (
    ContributorAvailability, ContributorEpisodeCredits, ContributorImages, ContributorKind,
    ContributorMediaScope, ContributorPage, ListScope, PersonCreditRole,
)

from core.tracking_access import catalog_access, profile_access, anime_is_visible, require_catalog_access

router = APIRouter()
CategoryDB = Annotated[AsyncSession, Depends(get_db, scope="function")]
CategoryViewer = Annotated[User, Depends(get_current_user)]


@router.get('/list-categories/{domain}')
async def category_preferences(domain: Literal['game', 'screen'], db: CategoryDB, viewer: CategoryViewer, response: Response) -> CategoryPresentation:
    from core import list_categories
    response.headers['Cache-Control'] = 'private, no-store'
    counts = await list_categories.membership_counts(db, viewer.id) if domain == 'game' else None
    return await list_categories.read(db, viewer.id, domain=domain, counts=counts)


@router.patch('/list-categories/{domain}')
async def update_category_preferences(domain: Literal['game', 'screen'], body: CategoryPatch, db: CategoryDB, viewer: CategoryViewer, response: Response) -> CategoryPresentation:
    from core import list_categories
    response.headers['Cache-Control'] = 'private, no-store'
    return await list_categories.save(db, viewer.id, body, domain=domain)


@router.delete('/entry/{media_id}')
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


@router.post('/import-history')
async def import_history(db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    from core.tracking_import import import_tracking_history
    return {'added':await import_tracking_history(db,viewer.id,initial_import=True)}


class PreferencePatch(BaseModel):
    watch_state_sync: Literal['conservative', 'immediate'] | None = None
    auto_confirm: bool | None = None
    auto_approve_uncertain_resume: bool | None = None
    combine_lists: bool | None = None
    show_movies_series: bool | None = None
    show_games: bool | None = None
    show_game_achievements: bool | None = None
    show_list_counts: bool | None = None
    hide_erotic_games: bool | None = None
    default_sort: Literal['title', 'score', 'progress', 'updated'] | None = None
    low_priority_notifications: bool | None = None
    low_priority_retention_days: int | None = Field(None, ge=1, le=90)
    show_new_ratings_popup: bool | None = None
    show_season_rating_popup: bool | None = None
    new_season_release_dates: bool | None = None
    new_season_releases: bool | None = None
    remove_specials_seasons: bool | None = None
    include_rereleases: bool | None = None
    game_min_ratings: int | None = Field(None, ge=0, le=10_000_000, strict=True)
    game_min_follows: int | None = Field(None, ge=0, le=10_000_000, strict=True)
    game_upcoming_min_follows: int | None = Field(None, ge=0, le=10_000_000, strict=True)
    game_released_min_score: int | None = Field(None, ge=0, le=100, strict=True)
    hide_ai_artwork: bool | None = None
    hide_ai_voices: bool | None = None
    hide_ai_music: bool | None = None


@router.get('/preferences')
async def preferences(db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    row=await db.get(TrackingPreferences,viewer.id)
    from models.users import UserSettings
    settings=await db.scalar(select(UserSettings).where(UserSettings.user_id == viewer.id))
    from core.viewer_preferences import preference_data
    return preference_data(row, settings)


@router.patch('/preferences')
async def set_preferences(body: PreferencePatch, background_tasks: BackgroundTasks,
                          db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from sqlalchemy.dialects.postgresql import JSONB, insert
    from core.game_browse_policy import AI_KEYWORDS, DEFAULTS
    from models.users import UserSettings

    json_fields = {'show_list_counts','include_rereleases','hide_erotic_games','watch_state_sync',
        'auto_approve_uncertain_resume',*DEFAULTS,*AI_KEYWORDS}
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


@router.get('/upcoming-seasons')
async def upcoming_seasons(db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.season_releases import upcoming_seasons_for_user

    results = await upcoming_seasons_for_user(db, viewer.id)
    if not await anime_is_visible(db):
        results = [item for item in results if not item.get('is_anime')]
    return {'results': results}


from core.notification_feed import review_priority, connection_failure_events, review_feed_data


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


@router.get('/notifications')
async def notifications(db: CategoryDB, viewer: CategoryViewer, response: Response) -> dict:
    from core.notification_feed import NotificationSources, notification_feed, notification_source_columns

    response.headers['Cache-Control'] = 'private, no-store'
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    prefs, *sources = (await db.execute(select(TrackingPreferences, *notification_source_columns(viewer.id, now))
        .select_from(User).outerjoin(TrackingPreferences, TrackingPreferences.user_id == User.id)
        .where(User.id == viewer.id))).one()
    return await notification_feed(db, viewer.id, prefs, sources=NotificationSources(*sources), now=now)


@router.get('/recent-events')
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


class SeenReviews(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=100)


@router.post('/recent-events/seen')
async def mark_events_seen(body: SeenReviews,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    rows=(await db.execute(select(SyncReview).where(SyncReview.user_id==viewer.id,SyncReview.id.in_(body.ids)))).scalars().all()
    now=datetime.utcnow()
    for row in rows:
        row.seen_at=now
        if row.state!='pending' and review_priority(row)=='low':row.dismissed_at=now
    await db.commit()
    return {'seen':len(rows)}


@router.delete('/recent-events/{event_id}')
async def dismiss_event(event_id:int,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    row=(await db.execute(select(SyncReview).where(SyncReview.id==event_id,SyncReview.user_id==viewer.id))).scalar_one_or_none()
    if not row:raise HTTPException(404,'Event not found')
    season_notice = row.kind in {'new_season_release_date','new_season_release'}
    if row.state=='pending' and not season_notice:raise HTTPException(409,'Resolve this event before dismissing it')
    row.dismissed_at=datetime.utcnow()
    if season_notice and row.state=='pending':row.state='corrected'
    await db.commit()
    return {'dismissed':True}


@router.get('/provider-ignores')
async def provider_ignores(db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    rows=(await db.execute(select(ProviderIgnore).where(ProviderIgnore.user_id==viewer.id).order_by(ProviderIgnore.provider,ProviderIgnore.title))).scalars().all()
    return {'results':[{'id':r.id,'provider':r.provider,'external_key':r.external_key,'title':r.title,'created_at':r.created_at} for r in rows]}


@router.delete('/provider-ignores/{ignore_id}')
async def remove_provider_ignore(ignore_id:int,db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    result=await db.execute(delete(ProviderIgnore).where(ProviderIgnore.id==ignore_id,ProviderIgnore.user_id==viewer.id))
    if not result.rowcount:raise HTTPException(404,'Ignored item not found')
    await db.commit();return {'removed':True}


class ReviewResolution(BaseModel):
    action: Literal['confirm','keep','change','match','ignore','add_watching','add_planning']
    status: TrackingStatus | None = None
    media_id: int | None = None
    related_review_ids: list[int] = Field(default_factory=list, max_length=99)


@router.post('/recent-events/{event_id}')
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


@router.get('/people/{username}/header')
async def person_header(username: str, db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.tracking_access import profile_header
    user, owner = await profile_access(db, username, viewer)
    return await profile_header(db, user, owner, viewer)


@router.get('/people/{username}/social')
async def person_social(
    username: str,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    response: Response,
) -> dict:
    from core import profile_social

    response.headers['Cache-Control'] = 'private, no-store'
    return await profile_social.read(db, background, username, viewer)


@router.get('/people/{username}/favorites')
async def people_favorites(
    username: str,
    response: Response,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    show_screen: bool = True,
    show_games: bool = True,
    game_offset: Annotated[int, Query(ge=0)] = 0,
):
    from core.game_access import allowed as games_allowed
    from core.profile_favorites import enabled, game_cards, read_prepared, screen_cards
    from core.tracking_access import profile_header

    response.headers['Cache-Control'] = 'private, no-store'
    if enabled():
        return await read_prepared(db, background, username, viewer, show_screen, show_games, game_offset)
    user, owner = await profile_access(db, username, viewer)
    profile = await profile_header(db, user, owner, viewer)
    screen = await screen_cards(db, user.id, await anime_is_visible(db)) if show_screen or not owner else []
    games = await game_cards(db, user.id, game_offset) if games_allowed(viewer) and (show_games or not owner) else None
    return {'profile': profile, 'screen': screen, 'games': games}


@router.get("/people/{username}")
async def person(username: str, background: BackgroundTasks, db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core import profile_social
    from core.activity_ratings import attach_series_ratings

    profile = await profile_social.read(db, background, username, viewer, counts=True)
    user_id = profile['id']
    entries = (await db.execute(select(TrackedEntry, Media).join(Media, Media.id == TrackedEntry.media_id).where(TrackedEntry.user_id == user_id))).all()
    if not await anime_is_visible(db):entries=[row for row in entries if not tracking_projection.is_anime(row[1])]
    scores = [score for entry, _ in entries if (score := effective_score(entry.rating_mode, entry.manual_score, entry.season_scores)) is not None]
    activity_rows = (await db.execute(select(TrackingActivity, Media).join(Media, Media.id == TrackingActivity.media_id)
        .where(TrackingActivity.user_id == user_id).order_by(TrackingActivity.created_at.desc()).limit(60))).all()
    if not await anime_is_visible(db):
        activity_rows = [row for row in activity_rows if not tracking_projection.is_anime(row[1])]
    prefs=await db.get(TrackingPreferences,user_id)
    show_anime = await anime_is_visible(db)
    favorite_media = {m.id: m for e, m in entries if e.favorite}
    for m in await db.scalars(select(Media).join(MediaFavorite, MediaFavorite.media_id == Media.id).where(MediaFavorite.user_id == user_id)):
        if show_anime or not tracking_projection.is_anime(m):
            favorite_media[m.id] = m
    favorite_order = list((prefs.favorite_order if prefs else None) or [])
    order_index = {media_id: index for index, media_id in enumerate(favorite_order)}
    favorites = sorted(favorite_media.values(), key=lambda m: (order_index.get(m.id, len(order_index)), m.id))
    recent_activity = tracking_projection.activity_data(activity_rows, limit=12)
    await attach_series_ratings(db, recent_activity, entries=(entry for entry, _ in entries), owner_id=user_id)
    return {**profile,
        "counts":{**profile['counts'], "movies":sum(m.media_type==MediaType.movie for e,m in entries),
                  "series":sum(m.media_type==MediaType.series for e,m in entries),
                  "completed":sum(e.status=='completed' for e,m in entries),"favorites":len(favorites),"rated":len(scores)},
        "average_score":round(sum(scores)/len(scores),1) if scores else None,
        "favorites":[tracking_projection.media_data(m) for m in favorites],
        "recent_activity":recent_activity}


class FavoriteOrderBody(BaseModel):
    media_ids: list[int] = Field(max_length=5000)

    @field_validator("media_ids")
    @classmethod
    def unique_media_ids(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("media_ids must not contain duplicates")
        return value


@router.put('/favorites/order')
async def reorder_favorites(body: FavoriteOrderBody, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    favorite_rows = (await db.execute(select(TrackedEntry.media_id, Media).join(
        Media, Media.id == TrackedEntry.media_id
    ).where(TrackedEntry.user_id == viewer.id, TrackedEntry.favorite.is_(True)))).all()
    favorites = {media_id: media for media_id, media in favorite_rows}
    for media in await db.scalars(select(Media).join(MediaFavorite, MediaFavorite.media_id == Media.id).where(MediaFavorite.user_id == viewer.id)):
        favorites[media.id] = media
    favorite_rows = list(favorites.items())
    show_anime = await anime_is_visible(db)
    visible_ids = {media_id for media_id, media in favorite_rows if show_anime or not tracking_projection.is_anime(media)}
    hidden_ids = {media_id for media_id, media in favorite_rows if not show_anime and tracking_projection.is_anime(media)}
    requested_ids = set(body.media_ids)
    if requested_ids != visible_ids:
        raise HTTPException(409, 'Favorite order must include every visible favorite exactly once')
    prefs = await db.get(TrackingPreferences, viewer.id)
    if prefs is None:
        prefs = TrackingPreferences(user_id=viewer.id)
        db.add(prefs)
    existing_hidden = [media_id for media_id in (prefs.favorite_order or []) if media_id in hidden_ids]
    new_hidden = [media_id for media_id, _ in favorite_rows if media_id in hidden_ids and media_id not in existing_hidden]
    prefs.favorite_order = [*body.media_ids, *existing_hidden, *new_hidden]
    await db.commit()
    return {"media_ids": body.media_ids}


@router.get('/quick-search/local')
@reader
async def quick_search_local(db: CategoryDB, viewer: CategoryViewer, response: Response,
                             q: Annotated[str, Query(max_length=100)], screen: bool = True,
                             games: bool = True, area: Literal['titles','contributors'] = 'titles') -> dict:
    from core.quick_local import suggestions
    response.headers['Cache-Control'] = 'private, no-store'
    return await suggestions(db, viewer, q.strip(), screen, games, area)


@router.get('/quick-search/contributors')
@reader
async def quick_search_contributors(
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
    q: Annotated[str, Query(max_length=100)] = '',
    kind: Literal['all', 'people', 'actor', 'staff', 'studio'] = 'all',
    work_domain: Literal['all', 'movies_series', 'game'] = 'all',
    group_people: bool = False,
    unfiltered: bool = False,
    search_id: Annotated[str | None, Query(pattern=r'^[a-zA-Z0-9-]{16,64}$')] = None,
    search_generation: Annotated[int, Query(ge=0, le=9007199254740991)] = 0,
) -> dict:
    term = q.strip()
    grouping = {'group_people': True} if kind == 'people' and group_people else {}
    if len(term) < 2:
        return {'results': {'people': []} if grouping else {'actor': [], 'staff': [], 'studio': []}}
    if unfiltered:
        grouping['expand'] = True
    from core.contributor_search import search_contributors
    from core.game_work import work_context, Priority
    if search_id:
        grouping.update(search_id=search_id, search_generation=search_generation)
    with work_context(Priority.FINISH, f'search-user:{viewer.id}', replace=True):
        return await search_contributors(db, viewer, term, kind, work_domain, **grouping)


@router.delete('/quick-search/demand/{search_id}')
async def release_search_demand(
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
    search_id: Annotated[str, Path(pattern=r'^[a-zA-Z0-9-]{16,64}$')],
    generation: Annotated[int, Query(ge=0, le=9007199254740991)],
) -> dict:
    from core.search_demand import release
    await release(db, viewer.id, search_id, generation)
    return {'released': True}


@router.get('/people-search')
async def people_search(q:str=Query('',max_length=100),db:AsyncSession=Depends(get_db, scope="function"),viewer:User=Depends(get_current_user)):
    term=q.strip()
    if not term:return {'results':[]}
    rows=(await db.execute(select(User,UserProfileData).join(UserProfileData,UserProfileData.user_id==User.id).where(
        UserProfileData.privacy_level==PrivacyLevel.public,
        User.username.ilike(f'%{term}%')
    ).order_by(User.username).limit(24))).all()
    followed=set((await db.execute(select(Follow.following_id).where(Follow.follower_id==viewer.id,
        Follow.following_id.in_([u.id for u,_ in rows])))).scalars()) if rows else set()
    return {'results':[{'id':u.id,'username':u.username,'display_name':u.username,
        'bio':p.bio,'has_avatar':bool(p.avatar_path),'following':u.id in followed,'owner':u.id==viewer.id} for u,p in rows]}


@router.post('/people/{username}/follow')
async def follow_person(
    username: str,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
) -> dict:
    from core import profile_social

    target_id = await db.scalar(select(User.id).join(UserProfileData, UserProfileData.user_id == User.id).where(
        User.username == username, UserProfileData.privacy_level == PrivacyLevel.public
    ).with_for_update(of=User, read=True, key_share=True))
    if target_id is None:
        raise HTTPException(404, 'Public profile not found')
    if target_id == viewer.id:
        raise HTTPException(422, 'You cannot follow yourself')
    await profile_social.add_follow(db, background, viewer.id, target_id)
    return {'following':True}


@router.delete('/people/{username}/follow')
async def unfollow_person(
    username: str,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User, Depends(get_current_user)],
) -> dict:
    from core import profile_social

    target_id = await db.scalar(select(User.id).where(User.username == username))
    if target_id is None:
        raise HTTPException(404, 'Profile not found')
    await profile_social.remove_follow(db, background, viewer.id, target_id)
    return {'following':False}


@router.get("/library")
async def library(db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from models.streaming_library import StreamingLibraryIntent

    observed = select(Collection.media_id).join(CollectionFile,
        CollectionFile.collection_id == Collection.id).where(
        Collection.user_id == viewer.id,
        (CollectionFile.source.in_(['stremio', 'nuvio']) | CollectionFile.library_member.is_(True)))
    selected = select(StreamingLibraryIntent.media_id).where(
        StreamingLibraryIntent.user_id == viewer.id,
        StreamingLibraryIntent.desired.is_(True))
    excluded = select(StreamingLibraryIntent.media_id).where(
        StreamingLibraryIntent.user_id == viewer.id,
        StreamingLibraryIntent.desired.is_(False))
    rows = (await db.execute(select(Media).where(
        Media.media_type.in_([MediaType.movie, MediaType.series]),
        or_(Media.id.in_(selected), (Media.id.in_(observed)) & ~Media.id.in_(excluded)),
    ).order_by(Media.title))).scalars().all()
    return {"results":[tracking_projection.media_data(m) for m in rows]}


class LibraryIntentPatch(BaseModel):
    in_library: bool


@router.get("/library/{media_id}")
async def get_library_state(media_id: int, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, "Title not found")
    from core.streaming_library import library_state
    return await library_state(db, viewer.id, media_id)


@router.put("/library/{media_id}")
async def update_library_state(media_id: int, body: LibraryIntentPatch, background_tasks: BackgroundTasks,
                               db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.streaming_library import deliver_library_intent, set_library_intent
    state = await set_library_intent(db, viewer.id, media_id, body.in_library)
    should_deliver = state.pop('_delivery_queued', False)
    if should_deliver:
        background_tasks.add_task(deliver_library_intent, viewer.id, media_id)
    return state


@router.post("/library/{media_id}/retry")
async def retry_library_delivery(media_id: int, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.streaming_library import dispatch_library_deliveries, library_state
    await dispatch_library_deliveries(db, viewer.id, media_id)
    return await library_state(db, viewer.id, media_id)


class EntryPatch(BaseModel):
    series_editor: SeriesEditorPatch | None = None
    status: TrackingStatus | None = None
    manual_score: float | None = None
    rating_mode: Literal["manual", "average"] | None = None
    season_scores: dict[int, float | None] | None = None
    favorite: bool | None = None
    notes: str | None = Field(None, max_length=10000)
    start_date: date | None = None
    finish_date: date | None = None
    rewatch_count: int | None = Field(None, ge=0, le=10000)
    progress: int | None = Field(None, ge=0)
    confirm_rollback: bool = False
    mark_released_watched: bool = False

    @field_validator("manual_score")
    @classmethod
    def score(cls, value):
        return normalize_score(value, 0.1)

    @field_validator("season_scores")
    @classmethod
    def seasons(cls, value):
        if value is None:
            return value
        if any(k < 0 or k > 1000 for k in value):
            raise ValueError("Invalid season")
        return {str(k): normalize_score(v, 0.1) for k, v in value.items()}


class ExternalEntryPatch(BaseModel):
    """Narrow write surface for scoped external API credentials."""
    model_config = {"extra": "forbid"}
    status: TrackingStatus | None = None
    progress: int | None = Field(None, ge=0)
    manual_score: float | None = None
    rating_mode: Literal["manual", "average"] | None = None
    season_scores: dict[int, float | None] | None = None

    @field_validator("manual_score")
    @classmethod
    def score(cls, value):
        return normalize_score(value, 0.5)

    @field_validator("season_scores")
    @classmethod
    def seasons(cls, value):
        if value is None:
            return value
        if any(k < 0 or k > 1000 for k in value):
            raise ValueError("Invalid season")
        return {str(k): normalize_score(v, 0.5) for k, v in value.items()}


@router.patch("/entry/{media_id}/external")
async def save_external_entry(media_id: int, body: ExternalEntryPatch, background_tasks: BackgroundTasks,
                              db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_tracking_write_user)):
    return await save_entry(media_id, EntryPatch(**body.model_dump(exclude_unset=True)), background_tasks, db, viewer)





@router.get('/contributors/{kind}/{contributor_key}/images')
async def contributor_portraits(
    kind: Literal['person', 'actor', 'staff'],
    contributor_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user)],
) -> ContributorImages:
    from core.contributor_images import contributor_images
    await catalog_access(db, viewer)
    if int(contributor_key.split(':')[1]) > 2147483647:
        raise HTTPException(422, 'Invalid contributor identifier')
    response.headers['Cache-Control'] = 'private, no-store'
    result = await contributor_images(db, viewer, kind=kind, key=contributor_key)
    if result is None:
        raise HTTPException(404, 'Contributor not found')
    return ContributorImages.model_validate(result)


@router.get('/contributors/person/{contributor_key}/availability', response_model_exclude_none=True)
async def person_tab_availability(
    contributor_key: Annotated[str,Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession,Depends(get_db, scope="function")],
    viewer: Annotated[User | None,Depends(get_optional_user_or_api_key)],
) -> ContributorAvailability:
    return await read_contributor_availability('person',contributor_key,response,db,viewer)


@router.get('/contributors/studio/{contributor_key}/availability', response_model_exclude_none=True)
async def studio_tab_availability(
    contributor_key: Annotated[str,Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession,Depends(get_db, scope="function")],
    viewer: Annotated[User | None,Depends(get_optional_user_or_api_key)],
) -> ContributorAvailability:
    return await read_contributor_availability('studio',contributor_key,response,db,viewer)


@router.get('/contributors/{kind}/{contributor_key}/availability', response_model_exclude_none=True)
async def contributor_domain_availability(
    kind: ContributorKind,
    contributor_key: Annotated[str,Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession,Depends(get_db, scope="function")],
    viewer: Annotated[User,Depends(get_current_user_or_api_key)],
) -> ContributorAvailability:
    return await read_contributor_availability(kind,contributor_key,response,db,viewer)


async def read_contributor_availability(kind,contributor_key,response,db,viewer):
    from core.contributor_availability import availability
    await catalog_access(db,viewer)
    if int(contributor_key.split(':')[1])>2147483647:raise HTTPException(422,'Invalid contributor identifier')
    response.headers['Cache-Control']='private, no-store'
    result=await availability(db,viewer,kind=kind,key=contributor_key)
    if result is None:raise HTTPException(404,'Contributor not found')
    return ContributorAvailability.model_validate(result)


@router.get('/contributors/person/{contributor_key}/series/{series_id}/episode-credits')
async def contributor_episode_credits(
    contributor_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    series_id: Annotated[int, Path(ge=1, le=2147483647)],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user)],
    after_season: Annotated[int | None, Query(ge=0)] = None,
    local_only: bool = False,
) -> ContributorEpisodeCredits:
    from core.contributor_episodes import episode_credits
    await catalog_access(db, viewer)
    if int(contributor_key.split(':')[1]) > 2147483647:
        raise HTTPException(422, 'Invalid contributor identifier')
    response.headers['Cache-Control'] = 'private, no-store'
    return ContributorEpisodeCredits.model_validate(await episode_credits(
        db, viewer, key=contributor_key, series_id=series_id, after_season=after_season, local_only=local_only))


@router.get('/contributors/{kind}/{contributor_key}')
async def contributor_details(
    kind: Literal['actor', 'staff', 'studio', 'person'],
    contributor_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    media_type: ContributorMediaScope = 'all',
    list_scope: ListScope = 'all',
    status: Literal['', 'watching', 'playing', 'played', 'completed', 'planning', 'paused', 'dropped'] = '',
    page: Annotated[int, Query(ge=1, le=500)] = 1,
    cursor: Annotated[str | None, Query(max_length=400)] = None,
    source: Literal['', 'local', 'provider'] = '',
    role: PersonCreditRole | None = None,
    include_tab_snapshot: bool = False,
    defer_cold: bool = False,
    category_candidates: bool = False,
    membership_revision: Annotated[str | None, Query(pattern=r'^[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}:[01]$')] = None,
) -> ContributorPage:
    response.headers['Cache-Control'] = 'private, no-store'
    return await read_contributor_details(db, viewer, kind, contributor_key, media_type=media_type, list_scope=list_scope,
        status=status, page=page, cursor=cursor, source=source, role=role,
        include_tab_snapshot=include_tab_snapshot, category_candidates=category_candidates,
        membership_revision=membership_revision, defer_cold=defer_cold)


async def read_contributor_details(db, viewer, kind, contributor_key, **options) -> ContributorPage:
    from core.contributor_details import ContributorCold, contributor_page
    from core.game_contributor_works import GameWorksChanged

    await catalog_access(db, viewer)
    if int(contributor_key.split(':')[1]) > 2147483647:
        raise HTTPException(422, 'Invalid contributor identifier')
    if not viewer and (options.get('list_scope', 'all') != 'all' or options.get('status')):
        raise HTTPException(401, 'Sign in to filter your list')
    try:
        result = await contributor_page(db, viewer, kind=kind, key=contributor_key, **options)
    except ContributorCold:
        raise HTTPException(202, 'Preparation required', headers={'Cache-Control': 'private, no-store'}) from None
    except GameWorksChanged:
        raise HTTPException(409, 'Game works changed. Refresh the works to continue.') from None
    except ValueError:
        raise HTTPException(422, 'Invalid timeline cursor') from None
    except RuntimeError:
        raise HTTPException(502, 'Unable to load more works. Try again.') from None
    if result is None:
        raise HTTPException(404, 'Contributor not found')
    return ContributorPage.model_validate(result)


@router.get('/studios/{studio_key}')
async def studio_metadata(
    studio_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
) -> StudioDetail:
    from core.statistics_studios import studio_detail
    await catalog_access(db, viewer)
    if int(studio_key.split(':', 1)[1]) > 2147483647:
        raise HTTPException(422, 'Invalid studio identifier')
    result = await studio_detail(db, studio_key)
    if not result:
        raise HTTPException(404, 'Studio not found')
    return StudioDetail.model_validate(result)


@router.get('/staff/{person_key}')
async def staff_metadata(
    person_key: Annotated[str, Path(pattern=r'^(catalogue|tmdb):[1-9][0-9]{0,9}$')],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
) -> PersonDetail:
    from core.statistics_staff import person_detail
    await catalog_access(db, viewer)
    if int(person_key.split(':', 1)[1]) > 2147483647:
        raise HTTPException(422, 'Invalid person identifier')
    result = await person_detail(db, person_key, show_anime=await anime_is_visible(db))
    if not result:
        raise HTTPException(404, 'Person not found')
    return PersonDetail.model_validate(result)








def encode_activity_cursor(created_at: datetime, row_id: int) -> str:
    raw = f"{created_at.isoformat()}|{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_activity_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        timestamp, row_id = raw.rsplit("|", 1)
        value = datetime.fromisoformat(timestamp)
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value, int(row_id)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(422, "Invalid activity cursor")


@router.get("/profile/{username}/{media_type}")
@reader
async def profile_list(username: str, media_type: Literal["movie", "series", "all"], db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    user, owner = await profile_access(db, username, viewer)
    from core.screen_list import rows_for_profile
    entries = await rows_for_profile(db, user.id, viewer, owner, media_type)
    following = False
    follows_you = False
    if viewer and not owner:
        following = (await db.execute(select(Follow.id).where(Follow.follower_id == viewer.id, Follow.following_id == user.id))).scalar_one_or_none() is not None
        follows_you = (await db.execute(select(Follow.id).where(Follow.follower_id == user.id, Follow.following_id == viewer.id))).scalar_one_or_none() is not None
    prefs=await db.get(TrackingPreferences,user.id)
    return {
        "profile": {"id": user.id, "username": user.username, "display_name": user.display_name,
                    "bio": user.profile.bio if user.profile else None, "profile_color": user.profile.profile_color if user.profile else "#3db4f2",
                    "has_avatar": bool(user.profile and user.profile.avatar_path)},
        "owner": owner, "following": following, "follows_you": follows_you,
        "combine_lists":True if prefs is None else prefs.combine_lists,
        "entries": entries,
    }


ScreenListDB = Annotated[AsyncSession, Depends(get_db, scope="function")]
ScreenListViewer = Annotated[User | None, Depends(get_optional_user_or_api_key)]
ScreenListScope = Literal['movie', 'series', 'all']


@router.get('/home/panels')
@reader
async def home_panels(db: ScreenListDB, token: Annotated[str, Depends(oauth2_scheme)], response: Response,
                      screen: bool = True, games: bool = True, sidebar: bool = False) -> dict:
    from core import home_panels as panels

    response.headers['Cache-Control'] = 'private, no-store'
    return await panels.read(db, strict_session_claims(token), screen=screen, games=games, sidebar=sidebar)


@router.get('/home/progress')
@reader
async def home_progress(db: ScreenListDB, viewer: Annotated[User, Depends(get_current_user)], response: Response) -> dict:
    from core import screen_list

    response.headers['Cache-Control'] = 'private, no-store'
    return await screen_list.home_progress(db, viewer)


@router.get('/home/activity')
@reader
async def home_activity(db: ScreenListDB, token: Annotated[str, Depends(oauth2_scheme)], response: Response,
                        screen: bool = True, games: bool = True) -> dict:
    from core import activity_cards, activity_feed, game_activity
    from core.game_access import allowed

    response.headers['Cache-Control'] = 'private, no-store'
    viewer_id, version = strict_session_claims(token)
    if activity_cards.enabled():
        cards, (screen, games) = await activity_feed.read(
            db, viewer_id=viewer_id, version=version, screen=screen, games=games, home=True)
        if cards is not None:
            return {'results': activity_feed.home_cards(cards), 'unavailable': []}
    viewer = await get_current_user(db=db, token=token)
    reads = {}
    if screen:
        reads['screen'] = lambda: activity(db, viewer)
    if games and allowed(viewer):
        async def game_results():
            return {'results': await game_activity.rows(db, game_activity.following_ids(viewer.id), public_only=True)}
        reads['game'] = game_results
    cards = {}
    unavailable = []
    for domain, load in reads.items():
        try:
            async with db.begin_nested():
                payload = await load()
        except Exception as error:
            logging.getLogger(__name__).warning('Home %s activity unavailable (%s)', domain, type(error).__name__)
            unavailable.append(domain)
            continue
        for card in payload['results']:
            previous = cards.get(card['key'])
            if previous is None or card['created_at'] > previous['created_at']:
                cards[card['key']] = card
    if reads and len(unavailable) == len(reads):
        raise HTTPException(503, 'Activity is temporarily unavailable.')
    ordered = sorted(cards.values(), key=lambda card: (card['created_at'], card['key']), reverse=True)
    return {'results': activity_feed.home_cards(ordered[:60]), 'unavailable': unavailable}


@router.get('/profile/{username}/{media_type}/list')
@reader
async def profile_list_page(username: str, media_type: ScreenListScope, db: ScreenListDB,
        viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks, status: TrackingStatus | None = None,
        sort: Literal['title', 'score', 'progress', 'updated'] = 'title',
        q: Annotated[str, Query(max_length=200)] = '', genre: Annotated[str, Query(max_length=200)] = '',
        year: Annotated[str | None, Query(pattern=r'^\d{4}$')] = None, favorites: bool = False,
        offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 100,
        include_local_filters: bool = False, include_resident_list: bool = False):
    from core import list_categories, profile_list_read_model, screen_list
    from core.tracking_access import screen_window_context
    if media_type == 'movie' and profile_list_read_model.enabled():
        from core import movie_profile_window
        response.headers['Cache-Control'] = 'private, no-store'
        return await movie_profile_window.window(db, username, viewer, status=status, sort=sort, q=q, genre=genre,
                                               year=year, favorites=favorites, offset=offset, limit=limit,
                                               include_local_filters=include_local_filters,
                                               include_resident_list=include_resident_list)
    response.headers['Cache-Control'] = 'private, no-store'
    filters = dict(status=status, sort=sort, q=q, genre=genre, year=year, favorites=favorites, offset=offset, limit=limit)
    prepared = None
    active = False
    if profile_list_read_model.indexed_enabled() and media_type != 'movie':
        from core import indexed_profile_placements
        header, presentation, show_anime, active, prepared = await indexed_profile_placements.select_page(
            db, username, viewer, media_type, include_resident_list=include_resident_list, **filters)
        if active and prepared is None:
            background_tasks.add_task(indexed_profile_placements.refresh_requested_owner, db.bind, header['id'])
    else:
        header, preferences, show_anime = await screen_window_context(db, username, viewer)
        presentation = list_categories.resolve('screen', preferences=preferences)
    user_id, owner = header['id'], header['owner']
    if prepared is not None:
        return {**prepared, 'profile': header, 'category_presentation': presentation}
    placements = {}
    if profile_list_read_model.enabled():
        show_anime, members = await profile_list_read_model.screen_members(db, background_tasks, user_id, media_type,
            progress=sort == 'progress', placements=placements, show_anime=show_anime, schedule_build=not active)
    else:
        members = None
    if members is None:
        members = await screen_list.members(db, user_id, media_type, progress=sort == 'progress', placements=placements,
            show_anime=show_anime)
    status_order = {category.id: index for index, category in enumerate(presentation.categories)}
    ids, page = screen_list.select_page(members, status_order=status_order, **filters)
    results = await screen_list.rows_for_profile(db, user_id, viewer, owner, media_type, ids, placements=placements,
        show_anime=show_anime)
    return {**page, 'results': results, 'profile': header,
        'category_presentation': presentation}


@router.get('/profile/{username}/{media_type}/index')
@reader
async def profile_list_index(username: str, media_type: ScreenListScope, db: ScreenListDB,
        viewer: ScreenListViewer, response: Response, background_tasks: BackgroundTasks):
    from core import list_categories, profile_list_read_model, screen_membership
    from core.screen_list import members
    user, owner = await profile_access(db, username, viewer)
    prepared = profile_list_read_model.enabled()
    canonical = screen_membership.Snapshot(media_type) if owner and prepared else None
    response.headers['Cache-Control'] = 'private, no-store'
    if prepared:
        show_anime, result = await profile_list_read_model.screen_members(db, background_tasks, user.id, media_type,
            progress=True, cap=10000, canonical=canonical)
    else:
        show_anime, result = await anime_is_visible(db), None
    if result is None:
        result = await members(db, user.id, media_type, progress=True, cap=10000, show_anime=show_anime, canonical=canonical)
    return {'complete': result is not None, 'results': [row.index_row() for row in result or []],
        **({'canonical_membership': canonical.payload(show_anime)} if canonical is not None and result is not None else {}),
        'category_presentation': await list_categories.read(db, user.id, domain='screen')}


@router.get('/profile/{username}/{media_type}/rows')
@reader
async def profile_list_rows(username: str, media_type: ScreenListScope, db: ScreenListDB,
        viewer: ScreenListViewer, response: Response,
        ids: Annotated[list[Annotated[int, Field(ge=-(1 << 52) + 1, le=2147483647)]], Query(min_length=1, max_length=100)]):
    from core.screen_list import rows_for_profile
    if 0 in ids:
        raise HTTPException(422, 'List row IDs cannot be zero')
    user, owner = await profile_access(db, username, viewer)
    response.headers['Cache-Control'] = 'private, no-store'
    return await rows_for_profile(db, user.id, viewer, owner, media_type, ids)


@router.get('/profile/{username}/series/{media_id}/seasons')
@reader
async def profile_series_seasons(username: str, media_id: Annotated[int, Path(gt=0, le=2147483647)],
        db: ScreenListDB, viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], response: Response):
    from core import screen_list, tracking_episode_loading

    user, owner = await profile_access(db, username, viewer)
    user_id = user.id
    response.headers['Cache-Control'] = 'private, no-store'
    row = (await db.execute(select(Media, TrackedEntry.season_scores).join(TrackedEntry,
        TrackedEntry.media_id == Media.id).where(Media.id == media_id, Media.media_type == MediaType.series,
        TrackedEntry.user_id == user_id))).one_or_none()
    if row is None or (tracking_projection.is_anime(row[0]) and not await anime_is_visible(db)):
        raise HTTPException(404, 'Tracked series not found')
    media, scores = row
    status = {}
    if owner and (media.tmdb_id or media.tvdb_id) and not tracking_episode_loading.fresh(media):
        status = await tracking_episode_loading.ensure(db, media, user_id, wait_timeout=.25)
        if status.get('ready') and not status.get('pending'):
            await db.refresh(media)
    summary = await screen_list.series_seasons(db, media, user_id, scores)
    return {**summary, 'pending': status.get('pending', False) and not status.get('error'),
            'retry_after': status.get('retry_after'), 'unavailable': bool(status.get('error') and not summary['seasons'])}


@router.post("/stats/refresh")
async def refresh_my_statistics(
    response: Response,
    viewer: Annotated[User, Depends(get_current_user)],
) -> StatisticsRefresh:
    from core.statistics_refresh import refresh_account

    response.headers["Cache-Control"] = "private, no-store"
    return await refresh_account(viewer.id)


@router.get("/stats/refresh")
async def my_statistics_refresh_status(
    response: Response,
    viewer: Annotated[User, Depends(get_current_user)],
) -> StatisticsRefresh:
    from core.statistics_refresh import refresh_status

    response.headers["Cache-Control"] = "private, no-store"
    return await refresh_status(viewer.id)


@router.get("/profile/{username}/stats/overview")
@reader
async def profile_stats_overview(
    username: str,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    media_type: Annotated[MediaScope, Query()] = "all",
) -> OverviewResponse:
    from core.statistics_snapshots import read_overview

    response.headers["Cache-Control"] = "private, no-store"
    return OverviewResponse.model_validate(await read_overview(db, username, viewer, media_type))


@router.get('/people/{username}/overview')
async def people_overview(
    username: str,
    response: Response,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    show_screen: bool = True,
    show_games: bool = True,
) -> dict:
    from core import profile_overview

    response.headers['Cache-Control'] = 'private, no-store'
    return await profile_overview.read(db, background, username, viewer, show_screen, show_games)


@router.get('/profile/{username}/stats/overview-summary')
async def profile_overview_summary(
    username: str,
    response: Response,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
) -> dict:
    from core import profile_overview_summary as summary

    response.headers['Cache-Control'] = 'private, no-store'
    return await summary.read(db, background, username, viewer)


@router.get("/profile/{username}/stats/summary")
@reader
async def profile_stats(username: str, media_type: Literal["movie", "series", "all"] = "all",
                        year: int | None = Query(None, ge=1900, le=2200), db: AsyncSession = Depends(get_db, scope="function"),
                        viewer: User | None = Depends(get_optional_user_or_api_key)):
    """Current list totals plus documented viewing statistics for a profile."""
    user, owner = await profile_access(db, username, viewer)
    following = False
    follows_you = False
    if viewer and not owner:
        following = (await db.execute(select(Follow.id).where(Follow.follower_id == viewer.id, Follow.following_id == user.id))).scalar_one_or_none() is not None
        follows_you = (await db.execute(select(Follow.id).where(Follow.follower_id == user.id, Follow.following_id == viewer.id))).scalar_one_or_none() is not None
    query = select(TrackedEntry, Media).join(Media, Media.id == TrackedEntry.media_id).where(
        TrackedEntry.user_id == user.id, Media.media_type.in_([MediaType.movie, MediaType.series]))
    if media_type != "all": query = query.where(Media.media_type == MediaType(media_type))
    entries = (await db.execute(query)).all()
    if not await anime_is_visible(db): entries = [row for row in entries if not tracking_projection.is_anime(row[1])]
    planning = [media for entry, media in entries if entry.status == "planning"]
    excluded_movies = {media.id for media in planning if media.media_type == MediaType.movie}
    excluded_shows = set()
    if planning:
        excluded_shows = set((await db.scalars(select(Show.id).where(or_(
            Show.tmdb_id.in_([media.tmdb_id for media in planning if media.media_type == MediaType.series and media.tmdb_id]),
            Show.tvdb_id.in_([media.tvdb_id for media in planning if media.media_type == MediaType.series and media.tvdb_id]),
        )))).all())
    entries = [(entry, media) for entry, media in entries if entry.status != "planning"]
    statuses = {status.value: 0 for status in TrackingStatus}
    scores, genres = [], {}
    for entry, media in entries:
        statuses[entry.status] = statuses.get(entry.status, 0) + 1
        score = effective_score(entry.rating_mode, entry.manual_score, entry.season_scores)
        if score: scores.append(float(score))
        for genre in tracking_projection.media_data(media)["genres"]: genres[genre] = genres.get(genre, 0) + 1

    events = (await db.execute(select(WatchEvent, Media).join(Media, Media.id == WatchEvent.media_id).where(
        WatchEvent.user_id == user.id, WatchEvent.completed.is_(True),
        Media.media_type.in_([MediaType.movie, MediaType.episode])))).all()
    events = [(event, media) for event, media in events
              if not (media.media_type == MediaType.movie and media.id in excluded_movies)
              and not (media.media_type == MediaType.episode and media.show_id in excluded_shows)]
    if media_type == "movie": events = [row for row in events if row[1].media_type == MediaType.movie]
    elif media_type == "series": events = [row for row in events if row[1].media_type == MediaType.episode]
    if year is not None: events = [row for row in events if row[0].watched_at and row[0].watched_at.year == year]
    movies = {media.id for _, media in events if media.media_type == MediaType.movie}
    episodes = {media.id for _, media in events if media.media_type == MediaType.episode}
    shows = {media.show_id for _, media in events if media.media_type == MediaType.episode and media.show_id}
    seasons = {(media.show_id, media.season_number) for _, media in events if media.media_type == MediaType.episode and media.show_id and (media.season_number or 0) > 0}
    documented_plays = sum(max(event.play_count or 1, 1) for event, _ in events)
    dated = [(event, media) for event, media in events if event.watched_at]
    estimated_minutes = sum((media.runtime or 0) * max(event.play_count or 1, 1) for event, media in dated)
    activity = {}
    for event, media in dated:
        bucket = activity.setdefault(event.watched_at.strftime("%Y-%m"), {"movies": 0, "episodes": 0})
        bucket["movies" if media.media_type == MediaType.movie else "episodes"] += max(event.play_count or 1, 1)
    distribution = {step / 2: 0 for step in range(1, 21)}
    for score in scores: distribution[score] = distribution.get(score, 0) + 1
    prefs = await db.get(TrackingPreferences, user.id)
    return {"profile":{"id":user.id,"username":user.username,"display_name":user.display_name,
                       "bio":user.profile.bio if user.profile else None,"profile_color":user.profile.profile_color if user.profile else "#3db4f2",
                       "has_avatar":bool(user.profile and user.profile.avatar_path),
                       "background_url":await profile_background_url(db,user.profile)},
            "owner":owner,"following":following,"follows_you":follows_you,
            "combine_lists":True if prefs is None else prefs.combine_lists,"media_type":media_type,"year":year,
            "current":{"total":len(entries),"statuses":statuses},
            "viewing":{"unique_titles":len(movies)+len(shows),"unique_movies":len(movies),"unique_episodes":len(episodes),
                       "unique_seasons":len(seasons),"repeat_views":max(0,documented_plays-len(movies)-len(episodes)),
                       "estimated_watch_minutes":estimated_minutes},
            "scores":{"average":round(sum(scores)/len(scores),1) if scores else None,"rated":len(scores),
                      "distribution":[{"score":score,"count":count} for score,count in distribution.items()]},
            "genres":[{"genre":genre,"count":count} for genre,count in sorted(genres.items(),key=lambda item:(-item[1],item[0]))],
            "activity":[{"month":month,**counts} for month,counts in sorted(activity.items())]}


class BrowseContextItem(BaseModel):
    id: int | None = Field(None, gt=0)
    tmdb_id: int | None = Field(None, gt=0)
    type: Literal['movie', 'series']


class BrowseContextRequest(BaseModel):
    items: list[BrowseContextItem] = Field(max_length=80)


@router.post('/browse/context')
async def browse_context(body: BrowseContextRequest, response: Response, db: AsyncSession = Depends(get_db, scope="function"),
                         viewer: User = Depends(get_current_user_or_api_key)):
    """Refresh only viewer-owned state for an already rendered browse selection."""
    response.headers['Cache-Control'] = 'private, no-store'
    await catalog_access(db, viewer)
    if not viewer or not body.items:
        return {'items': []}
    from core.tracking_editor import attach_editor_context
    rows = [{**item.model_dump(), 'id': None if item.tmdb_id else item.id}
            for item in body.items if item.id or item.tmdb_id]
    await attach_editor_context(db, viewer, rows)
    return {'items': rows}


@router.get('/browse/contributors/{kind}')
@reader
async def contributor_directory(
    kind: Literal['staff', 'studio'],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    scope: Literal['all', 'screen', 'movie', 'series', 'game'] = 'all',
    sort: Literal['popular', 'birthdays', 'credits', 'name'] | None = None,
    page: Annotated[int, Query(ge=1, le=100)] = 1,
    day: Annotated[str | None, Query(pattern=r'^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$')] = None,
    job: StaffJob | None = None,
    preview: bool = False,
) -> dict:
    from core.contributor_browse import browse_contributors
    from core.game_access import allowed, require
    from core.game_content import hide_erotic_games

    await catalog_access(db, viewer)
    if scope == 'game':
        if viewer is None:
            raise HTTPException(401, 'Sign in to use Games')
        require(viewer)
    if kind == 'studio':
        sort = sort or 'credits'
        if sort not in ('credits', 'name'):
            raise HTTPException(422, 'Studio sorting supports catalogue credits or name')
    else:
        sort = sort or 'popular'
        if sort not in ('popular', 'birthdays'):
            raise HTTPException(422, 'Staff sorting supports person popularity or birthdays')
    screen = tuple(domain for domain in ('movie', 'series') if scope in ('all', 'screen', domain))
    games = ('game',) if scope in ('all', 'game') and allowed(viewer) else ()
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await browse_contributors(db, kind=kind, domains=screen + games, sort=sort, page=page, day=day,
            job=job if kind == 'staff' else None, preview=preview,
            show_anime=await anime_is_visible(db) if screen else True,
            hide_erotic=await hide_erotic_games(db, viewer.id) if games else True)
    except TimeoutError as exc:
        raise HTTPException(503, 'Contributor rankings are temporarily unavailable') from exc


@router.get('/browse/facets')
@reader
async def browse_facets(response: Response, media_type: Literal['movie', 'series'] = 'movie', region: str | None = Query(None, pattern='^[A-Z]{2}$'), genres: Annotated[str, Query(max_length=200)] = '', db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.browse import GENRES, MOVIE_GENRES, TV_GENRES, local_providers
    from core import tmdb
    settings = await settings_store.screen_discovery_settings(db, viewer)
    require_catalog_access(viewer, settings.allow_guests)
    response.headers['Cache-Control'] = 'private, no-store'
    region = region or settings.country or 'US'
    key = settings.tmdb_key
    providers = []
    notice = None
    if key:
        try:
            data = await tmdb._get(f"{tmdb.TMDB_BASE}/watch/providers/{'movie' if media_type == 'movie' else 'tv'}", headers=tmdb.get_headers(key), params={'watch_region': region})
            providers = [{'id': p['provider_id'], 'name': p['provider_name']} for p in data.get('results', [])]
        except Exception:
            notice = 'Streaming services are temporarily unavailable.'
    else:
        notice = 'A TMDB key is needed to load streaming services.'
    if not providers:
        providers = await local_providers(db, region)
    allowed = MOVIE_GENRES if media_type == 'movie' else TV_GENRES
    options = [{'id': i, 'name': GENRES[i]} for i in sorted(allowed, key=lambda i: GENRES[i])]
    options.extend({'id': value, 'name': value[5:]} for value in browse_genres(genres) if isinstance(value, str))
    return {'genres': options, 'providers': providers, 'notice': notice,
        'cinema_country':settings.country}


def browse_genres(value: str) -> list[int | str]:
    parts = value.split(',') if value else []
    if len(parts) > 12:
        raise HTTPException(422, 'Choose up to 12 valid filters')
    result = []
    for part in parts:
        if not part:
            raise HTTPException(422, 'Choose up to 12 valid filters')
        if part.startswith('name:') and 0 < len(part[5:]) <= 80 and part[5:].strip() == part[5:] and not any(ord(c) < 32 for c in part):
            result.append(part)
        else:
            result.extend(browse_ids(part))
    return list(dict.fromkeys(result))


def browse_ids(value: str) -> list[int]:
    if not value:
        return []
    parts = value.split(',')
    if len(parts) > 12 or any(not p.isdecimal() or not 0 < int(p) < 2147483647 for p in parts):
        raise HTTPException(422, 'Choose up to 12 valid filters')
    return list(dict.fromkeys(map(int, parts)))


@router.get('/browse/sections')
@reader
async def browse_sections(response: Response, media_type: Literal['movie', 'series'] = 'movie', region: str | None = Query(None, pattern='^[A-Z]{2}$'), min_score: Annotated[float, Query(ge=0, le=10)] = 0, unfiltered: Annotated[bool, Query()] = False, stream: Annotated[bool, Query()] = False, db: AsyncSession = Depends(get_db, scope="request"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.browse import browse_sections as sections
    settings = await settings_store.screen_discovery_settings(db, viewer)
    require_catalog_access(viewer, settings.allow_guests)
    response.headers['Cache-Control'] = 'private, no-store'
    options = dict(media_type=media_type, region=region or settings.country or 'US',
                              show_anime=settings.show_anime, key=settings.tmdb_key, mdblist_key=settings.mdblist_key,
                              **browse_result_filters(settings.minimum_runtime, settings.excluded_categories,
                                                      surface='popular', unfiltered=unfiltered),
                              unfiltered=unfiltered, min_score=min_score)
    if stream:
        from core.browse import iter_browse_sections
        async def updates():
            try:
                async for update in iter_browse_sections(db, viewer, progressive=True, **options):
                    yield json.dumps(jsonable_encoder(update), separators=(',', ':')) + '\n'
            except Exception:
                yield json.dumps({'error': 'Unable to load titles. Try again.'}) + '\n'
        return StreamingResponse(updates(), media_type='application/x-ndjson',
            headers={'Cache-Control': 'private, no-store', 'X-Accel-Buffering': 'no'})
    try:
        return await sections(db, viewer, **options)
    except Exception:
        raise HTTPException(502, 'Unable to load titles. Try again.')


@router.get('/browse')
@reader
async def browse(response: Response, request: Request, q: str = Query('', max_length=200), media_type: Literal['movie', 'series'] = 'movie',
                 page: int = Query(1, ge=1, le=500), genres: str = Query('', max_length=200),
                 start: date | None = None, end: date | None = None, status: Literal['', 'airing', 'returning', 'finished', 'cancelled', 'upcoming', 'released'] = '',
                 provider: int | None = Query(None, ge=1), region: str | None = Query(None, pattern='^[A-Z]{2}$'),
                 sort: Literal['trending', 'popular', 'score', 'newest', 'oldest', 'upcoming', 'title'] = 'popular', source: Literal['', 'local', 'remote'] = '',
                 min_score: Annotated[float, Query(ge=0, le=10)] = 0,
                 cinema: Annotated[bool, Query()] = False,
                 unfiltered: Annotated[bool, Query()] = False,
                 include_returning: Annotated[bool, Query(include_in_schema=False)] = True,
                 include_rereleases: Annotated[bool | None, Query()] = None,
                 timeline: Annotated[bool, Query()] = False,
                 cursor: Annotated[str | None, Query(max_length=160)] = None,
                 window_target: Annotated[int | None, Query(ge=24, le=96)] = None,
                 preview: bool = False,
                 membership_revision: Annotated[str | None, Query(pattern=r'^[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}:[01]$')] = None,
                 db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.browse import browse_page, browse_window, MOVIE_GENRES, TV_GENRES
    from core.chronological_discovery import upcoming_request
    from core.browse_cursor import ExpiredSearchCursor, InvalidSearchCursor, decode_search_cursor
    try:
        positions=decode_search_cursor(cursor)
    except ExpiredSearchCursor:
        raise HTTPException(422,'Search cursor expired') from None
    except ValueError:
        raise HTTPException(422,'Invalid search cursor') from None
    settings = await settings_store.screen_discovery_settings(db, viewer, membership_revision=membership_revision)
    require_catalog_access(viewer, settings.allow_guests)
    response.headers['Cache-Control'] = 'private, no-store'
    if include_rereleases is None:
        include_rereleases = settings.include_rereleases
    country = region or settings.country
    region = country or 'US'
    genre_ids = browse_genres(genres)
    allowed = MOVIE_GENRES if media_type == 'movie' else TV_GENRES
    if not {value for value in genre_ids if isinstance(value, int)}.issubset(allowed) or (start and end and start > end):
        raise HTTPException(422, 'Check genres and release dates')
    if (media_type == 'movie' and status not in ('', 'released', 'upcoming')) or (media_type == 'series' and status == 'released'):
        raise HTTPException(422, 'Choose a status for this media type')
    upcoming = upcoming_request({'status': status, 'sort': sort})
    try:
        options = dict(term=q.strip(), media_type=media_type, page=page, source=source, cursor=positions, event_view=timeline,
            season_context_size=None,
            membership_current=settings.membership_current,
            show_anime=settings.show_anime, key=settings.tmdb_key, mdblist_key=settings.mdblist_key, genres=genre_ids,
            start=start.isoformat() if start else None, end=end.isoformat() if end else None,
            status=status, provider=provider, region=region, sort=sort,
            **browse_result_filters(settings.minimum_runtime, settings.excluded_categories,
                                    surface='upcoming' if upcoming else 'search' if q.strip() else sort,
                                    unfiltered=unfiltered),
            min_score=min_score, cinema=cinema and media_type=='movie', audience_curation=not unfiltered,
            include_returning=include_returning, include_rereleases=include_rereleases,
            cinema_country=country if cinema and media_type=='movie' else None)
        if preview:
            return await browse_page(db, viewer, **options, preview=True)
        if window_target is not None and options['term'] and page == 1 and not cursor:
            result = await browse_window(db, viewer, target=window_target, disconnected=request.is_disconnected, **options)
            return result if result is not None else Response(status_code=499)
        return await browse_page(db, viewer, **options)
    except InvalidSearchCursor as error:
        raise HTTPException(422, str(error)) from None
    except Exception:
        raise HTTPException(502, 'Unable to load more titles. Try again.')


@router.get("/catalog")
async def catalog(q: str = "", media_type: Literal["movie", "series"] = "movie",
                  region: str | None = Query(None, pattern='^[A-Z]{2}$'),
                  unfiltered: Annotated[bool, Query()] = False,
                  scan_empty: Annotated[bool, Query()] = False,
                  db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.browse import browse_page
    await catalog_access(db, viewer)
    term = q.strip()[:200]
    key = await settings_store.get_user_tmdb_key(db, viewer.id if viewer else None)
    filters = dict(term=term, media_type=media_type, show_anime=await anime_is_visible(db), key=key,
        genres=[], start=None, end=None, status='', provider=None, region=region or 'US',
        sort='popular' if term else 'title', audience_curation=not unfiltered,
        **({'min_runtime': 0, 'excluded_genres': []} if unfiltered else await result_filters(db, viewer)),
        **screen_thresholds('search', unfiltered=unfiltered))
    result = await browse_page(db, viewer, page=1, source='' if term else 'local', **filters)
    if scan_empty and term:
        from core.browse_cursor import decode_search_cursor
        # Empty early provider pages are not proof of an empty curated search.
        # Match the bounded six-page selection used by curated title search.
        for _ in range(5):
            if result['results'] or not result['has_more'] or result.get('notice'):
                break
            result = await browse_page(db, viewer, page=result['page'] + 1, source=result['source'],
                                       cursor=decode_search_cursor(result.get('cursor')), **filters)
    return result


@router.get('/catalog/{media_type}/{tmdb_id}/preview')
async def catalog_preview(
    media_type: Literal['movie', 'series'],
    tmdb_id: Annotated[int, Path(gt=0, le=2147483647)],
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)],
):
    from core import tmdb
    from core.browse import GENRES
    from core.screen_local_search import mirrored_title
    await catalog_access(db, viewer)
    key = await settings_store.get_user_tmdb_key(db, viewer.id if viewer else None)
    raw = await mirrored_title(db, media_type, tmdb_id, preview=True)
    if not key and raw is None:
        raise HTTPException(409, 'A TMDB key is required to load this title')
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        raw = raw or await (tmdb.get_movie_light if media_type == 'movie' else tmdb.get_show_light)(tmdb_id, api_key=key)
    except Exception:
        raise HTTPException(502, 'Title metadata is temporarily unavailable') from None
    if raw.get('id') != tmdb_id or raw.get('adult') or (
        not await anime_is_visible(db) and tracking_projection.is_anime(
            type('Candidate', (), {'tmdb_data': raw})())
    ):
        raise HTTPException(404, 'Title not found')
    date = raw.get('release_date') or raw.get('first_air_date') or ''
    return {'id':None,'tmdb_id':tmdb_id,'type':media_type,'title':raw.get('title') or raw.get('name'),
            'overview':raw.get('overview'),'poster':raw.get('poster_path'),'backdrop':raw.get('backdrop_path'),
            'runtime':raw.get('runtime'),'release_date':date,'year':date[:4], 'tmdb_score':raw.get('vote_average'),
            'genres':[g.get('name') or GENRES.get(g.get('id'), '') for g in raw.get('genres') or []]}


@router.post("/catalog/{media_type}/{tmdb_id}")
async def import_catalog_title(media_type: Literal['movie','series'], tmdb_id: Annotated[int, Path(gt=0, le=2147483647)], db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key)):
    from core.enrichment import create_media_safely, enrich_media
    from core.screen_local_search import mirrored_title
    await catalog_access(db, viewer)
    key = await settings_store.get_user_tmdb_key(db, viewer.id if viewer else None)
    media = (await db.execute(select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType(media_type)))).scalar_one_or_none()
    if media is None:
        raw = await mirrored_title(db, media_type, tmdb_id)
        if raw is None and not key:
            raise HTTPException(409, 'A TMDB key is required to load this title')
        try:
            media, created = await create_media_safely(db, tmdb_id, MediaType(media_type), title='')
            if created:
                await enrich_media(media, api_key=key, **({'mirrored_data': raw} if raw else {}))
            if not media.title:
                raise ValueError('No title returned')
            await db.commit()
        except Exception:
            await db.rollback()
            raise HTTPException(502, 'Unable to load title metadata; try again later')
    # Optional credits use the detail page's background endpoint after redirect.
    return {'id':media.id}


@router.get("/editor/{media_id}")
async def editor_context(media_id: int, db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                         viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, "Title not found")
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, "Title not found")
    from core.tracking_editor import attach_editor_context
    rows = [tracking_projection.media_data(media)]
    await attach_editor_context(db, viewer, rows, media_rows=[media])
    from core.tracking_editor import progress_context
    rows[0].update(await progress_context(db, media, rows[0]['entry']))
    return rows[0]


async def detail_seasons(db, media, viewer, *, include_episodes=True, background_tasks=None, season_inputs=None, release=None):
    from core import series_read_model
    if media.media_type == MediaType.series and series_read_model.enabled():
        return await series_read_model.seasons(db, media, viewer, include_episodes=include_episodes,
                                               background_tasks=background_tasks, season_inputs=season_inputs, release=release)
    seasons = [dict(s) for s in (media.tmdb_data or {}).get('seasons', [])]
    if not include_episodes:
        return [{**season, 'episodes': [], 'released_count': None, 'watched_count': 0} for season in seasons]
    from core.tracking_metadata import released_episodes as catalogue_episodes
    all_episodes = await catalogue_episodes(db, media, include_unreleased=True) if media.media_type == MediaType.series else []
    release = EpisodeRelease(media.tvdb_air_schedule)
    released_ids = {episode.id for episode in all_episodes if release.is_released(
        episode.release_date, (episode.tmdb_data or {}).get('tracking_import_released'))}
    watched = set()
    if viewer and all_episodes:
        watched = set((await db.execute(select(WatchEvent.media_id).where(
            WatchEvent.user_id == viewer.id, WatchEvent.media_id.in_([e.id for e in all_episodes]),
            WatchEvent.completed.is_(True)))).scalars())
    for season in seasons:
        season_episodes = [e for e in all_episodes if e.season_number == season.get('season_number')]
        released = [e for e in season_episodes if e.id in released_ids]
        season['released_count'] = len(released) if (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at') else None
        season['watched_count'] = sum(e.id in watched for e in released)
        season['episodes'] = [{'id':episode.id, 'episode_number':episode.episode_number,
            'title':episode.title, 'air_date':episode.release_date, 'runtime':episode.runtime,
            'air_at':release.air_at(episode.release_date),
            'image':episode.poster_path or (episode.tmdb_data or {}).get('still_path'),
            'watched':episode.id in watched, 'released':episode.id in released_ids}
            for episode in season_episodes]
    return seasons


@router.get('/title/{media_id}/seasons')
@reader
async def title_seasons(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
        viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)], response: Response,
        background_tasks: BackgroundTasks,
        revision: Annotated[str | None, Query(max_length=80)] = None):
    response.headers['Cache-Control'] = 'private, no-store'
    return await read_title_seasons(db, media_id, viewer, background_tasks, revision)


@router.get('/title/{media_id}/seasons-fragment')
@reader
async def title_seasons_fragment(media_id: Annotated[int, Path(gt=0, le=2147483647)], db: ScreenListDB,
        token: Annotated[str | None, Depends(oauth2_scheme_optional)], response: Response,
        background_tasks: BackgroundTasks, revision: Annotated[str | None, Query(max_length=80)] = None) -> dict:
    viewer, remove_specials = None, True
    if token:
        user_id, version = strict_session_claims(token)
        row = (await db.execute(select(User, func.coalesce(TrackingPreferences.remove_specials_seasons, True))
            .options(load_only(User.id, raiseload=True))
            .outerjoin(TrackingPreferences, TrackingPreferences.user_id == User.id)
            .where(User.id == user_id, User.session_version == version))).one_or_none()
        if row is None:
            raise invalid_session()
        user, remove_specials = row
        viewer = _work_user(user)
    data = await read_title_seasons(db, media_id, viewer, background_tasks, revision, fragment=True)
    response.headers['Cache-Control'] = 'private, no-store'
    return {**data, 'signed_in': viewer is not None, 'remove_specials': remove_specials}


async def _season_parent(db, media_id, *, prepared):
    if prepared:
        from core.series_read_model import PARENT_VERSION

        parent = select(Media, PARENT_VERSION).where(Media.id == media_id).execution_options(populate_existing=True)
        media, version = (await db.execute(parent)).one_or_none() or (None, None)
    else:
        media, version = await db.get(Media, media_id), None
    if not media or media.media_type != MediaType.series:
        raise HTTPException(404, 'Series not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Series not found')
    return media, version


async def read_title_seasons(db, media_id, viewer, background_tasks, revision, *, fragment=False):
    from core import series_read_model, series_release_index
    from core.tracking_episode_loading import complete, ensure, fresh, state
    from core.tracking_metadata import SeriesReleaseRows, airtime_cache_needs_refresh, native_show_query

    await catalog_access(db, viewer)
    prepared = series_release_index.enabled()
    media, version = await _season_parent(db, media_id, prepared=prepared)
    if fresh(media):
        status = {'state': 'ready', 'ready': True, 'pending': False}
    else:
        status = await ensure(db, media, viewer.id if viewer else None,
            wait_for_refresh=airtime_cache_needs_refresh(media, media.status) or
            bool(revision and revision == (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at')))
        if prepared:
            media, version = await _season_parent(db, media_id, prepared=True)
        else:
            await db.refresh(media)
    season_inputs = release_rows = None
    if prepared and status['ready']:
        bundle = await series_read_model.prepared_seasons(db, media, version)
        if bundle is not None:
            payload, season_rows, all_current = bundle
            prepared_releases = series_release_index.PreparedReleaseRows(media, payload)
            if all_current and prepared_releases.ready:
                release_rows = prepared_releases
                season_inputs = (release_rows.show_id, season_rows)
        if season_inputs is None:
            # Reload all catalogue inputs in one snapshot before mixing live
            # positions with season documents and any missing live episode rows.
            await db.commit()
            await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
            await catalog_access(db, viewer)
            media, _ = await _season_parent(db, media_id, prepared=True)
            if complete(media):
                if bundle is None:
                    series_release_index.schedule(background_tasks, db.bind, media.id)
                show_query = native_show_query(media)
                show_id = await db.scalar(show_query) if show_query is not None else None
                release_rows = SeriesReleaseRows(media, show_id=show_id, binding_resolved=True)
                season_inputs = (show_id, None)
            else:
                status = state(False)
    entry = await db.scalar(select(TrackedEntry).where(TrackedEntry.user_id == viewer.id,
        TrackedEntry.media_id == media.id)) if viewer else None
    editor_entry = tracking_projection.entry_data(entry, media, True) if entry else None
    from core.tracking_editor import progress_context
    progress = await progress_context(db, media, editor_entry, release_rows=release_rows) if status['ready'] else {}
    header = {'id': media.id, 'type': media.media_type.value} if fragment else tracking_projection.media_data(media)
    return {**header, 'season_status': status,
        'catalogue_revision': (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'),
        'episodes_loaded': status['ready'], 'seasons': await detail_seasons(db, media, viewer,
            include_episodes=status['ready'], background_tasks=background_tasks, season_inputs=season_inputs,
            release=release_rows.release if release_rows else None),
        'entry': editor_entry, **progress}


@router.get("/title/{media_id}")
@reader
async def title(media_id: int, background_tasks: BackgroundTasks,
        db: AsyncSession = Depends(get_db, scope="function"), viewer: User | None = Depends(get_optional_user_or_api_key),
        episodes: Annotated[bool, Query()] = True):
    return await read_title(db, media_id, viewer, background_tasks, episodes)


def _attach_title_detail_joins(query, media_id, viewer_id, *, episodes: bool):
    from sqlalchemy import String, bindparam, column, text as sql_text
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.orm import aliased
    from core import movie_read_model, related_read_model, series_read_model, series_release_index

    names = []
    if viewer_id is not None:
        friend_entry = aliased(TrackedEntry)
        friend_user = aliased(User)
        friend_profile = aliased(UserProfileData)
        friends = (
            select(func.jsonb_agg(func.jsonb_build_object(
                'id', friend_user.id,
                'username', friend_user.username,
                'display_name', friend_profile.display_name,
                'has_avatar', friend_profile.avatar_path.is_not(None),
                'status', friend_entry.status,
                'rating_mode', friend_entry.rating_mode,
                'manual_score', friend_entry.manual_score,
                'season_scores', friend_entry.season_scores,
            )))
            .select_from(friend_entry)
            .join(friend_user, friend_user.id == friend_entry.user_id)
            .join(friend_profile, friend_profile.user_id == friend_user.id)
            .join(Follow, Follow.following_id == friend_user.id)
            .where(
                Follow.follower_id == viewer_id,
                friend_profile.privacy_level == PrivacyLevel.public,
                friend_entry.media_id == Media.id,
            )
            .correlate(Media)
            .scalar_subquery()
        )
        query = query.add_columns(case((Media.id.is_not(None), friends)).label('title_friends'))
        names.append('title_friends')

    clauses = []
    params = {}
    bind_specs = []
    if isinstance(media_id, int):
        params['title_doc_identity'] = str(media_id)
    else:
        bind_specs.append(bindparam('title_doc_identity', type_=String))
    sample_id = media_id if isinstance(media_id, int) else 0
    if not episodes and series_release_index.enabled():
        rkey = series_release_index.key(sample_id)
        clauses.append("(media.media_type = 'series' AND d.namespace = :sr_ns AND d.variant = :sr_var AND d.schema_version = :sr_ver)")
        params.update(sr_ns=rkey.namespace, sr_var=rkey.variant, sr_ver=rkey.schema_version)
    if related_read_model.enabled():
        rel_key = related_read_model.document_key(False, sample_id)
        clauses.append("(d.namespace = :rel_ns AND d.variant = :rel_var AND d.schema_version = :rel_ver)")
        params.update(rel_ns=rel_key.namespace, rel_var=rel_key.variant, rel_ver=rel_key.schema_version)
    if movie_read_model.enabled():
        mkey = movie_read_model.screen_key(sample_id, MediaType.movie)
        clauses.append("(media.media_type = 'movie' AND d.namespace = :md_ns AND d.variant = :md_var AND d.schema_version = :md_ver)")
        params.update(md_ns=mkey.namespace, md_var=mkey.variant, md_ver=mkey.schema_version)
    if series_read_model.enabled():
        skey = movie_read_model.screen_key(sample_id, MediaType.series)
        clauses.append("(media.media_type = 'series' AND d.namespace = :sd_ns AND d.variant = :sd_var AND d.schema_version = :sd_ver)")
        params.update(sd_ns=skey.namespace, sd_var=skey.variant, sd_ver=skey.schema_version)
    if clauses:
        docs_sub = sql_text(f"""
            SELECT jsonb_object_agg(d.namespace, jsonb_build_object('payload', d.payload, 'revision', d.revision)) AS docs
            FROM read_model_documents d
            WHERE media.id IS NOT NULL
              AND d.identity = :title_doc_identity
              AND NOT d.deleted AND NOT d.stale
              AND ({' OR '.join(clauses)})
        """).bindparams(*bind_specs, **params).columns(column('docs', JSONB)).scalar_subquery()
        query = query.add_columns(docs_sub.label('title_docs'))
        names.append('title_docs')
    return query, names


def attach_title_read(query, media_id, viewer_id, *, episodes: bool = False):
    """Attach a warm movie/series detail read onto an outer viewer-context query."""
    from models import GlobalSettings

    query = (
        query.outerjoin(Media, (Media.id == media_id) & Media.media_type.in_((MediaType.movie, MediaType.series)))
        .options(undefer(Media.screen_character_observation))
        .outerjoin(TrackedEntry, (TrackedEntry.media_id == Media.id) & (TrackedEntry.user_id == viewer_id))
        .outerjoin(MediaFavorite, (MediaFavorite.media_id == Media.id) & (MediaFavorite.user_id == viewer_id))
        .add_columns(Media, TrackedEntry, MediaFavorite.media_id.label('favorite_media_id'),
                     GlobalSettings.show_anime.label('show_anime'))
    )
    names = ['Media', 'TrackedEntry', 'favorite_media_id', 'show_anime']
    query, detail_names = _attach_title_detail_joins(query, media_id, viewer_id, episodes=episodes)
    return query, [*names, *detail_names]


def unpack_attached_title(values, names):
    from types import SimpleNamespace

    mapping = dict(zip(names, values))
    if mapping.get('Media') is None:
        return None
    return SimpleNamespace(**mapping)


async def read_title(db, media_id, viewer, background_tasks, episodes, *, profile_loaded=False,
                     scores_configured: bool | None = None, prefetched=None):
    await catalog_access(db, viewer)
    from core import movie_read_model, related_read_model, series_read_model, series_release_index
    from core.read_models import Document
    from core.screen_character_art import character_readiness
    from models import GlobalSettings

    use_release_index = not episodes and series_release_index.enabled()
    use_related = related_read_model.enabled()
    if prefetched is not None:
        row = prefetched[0]
    else:
        query = (select(Media)
            .where(Media.id == media_id, Media.media_type.in_((MediaType.movie, MediaType.series)))
            .options(undefer(Media.screen_character_observation))
            .add_columns(select(GlobalSettings.show_anime).where(GlobalSettings.id == 1).scalar_subquery().label('show_anime')))
        if viewer:
            query = query.add_columns(TrackedEntry, MediaFavorite.media_id.label('favorite_media_id')).outerjoin(
                TrackedEntry, (TrackedEntry.media_id == Media.id) & (TrackedEntry.user_id == viewer.id)
            ).outerjoin(MediaFavorite, (MediaFavorite.media_id == Media.id) & (MediaFavorite.user_id == viewer.id))
            if not profile_loaded:
                query = query.add_columns(UserProfileData.minimum_movie_runtime, UserProfileData.excluded_categories).outerjoin(
                    UserProfileData, UserProfileData.user_id == viewer.id)
        query, _ = _attach_title_detail_joins(query, media_id, viewer.id if viewer else None, episodes=episodes)
        row = (await db.execute(query)).one_or_none()
    if row is None:
        raise HTTPException(404, "Title not found")
    media = row.Media
    show_anime = bool(row.show_anime)
    if tracking_projection.is_anime(media) and not show_anime:
        raise HTTPException(404,"Title not found")
    # First render reads local metadata only. Optional provider enrichment is
    # requested separately after the page becomes interactive.
    entry = None
    favorite = False
    minimum_runtime, excluded_categories = None, None
    friends = []
    if viewer:
        entry, favorite_id = row.TrackedEntry, row.favorite_media_id
        if not profile_loaded:
            minimum_runtime, excluded_categories = row.minimum_movie_runtime, row.excluded_categories
        elif viewer.profile:
            minimum_runtime = viewer.profile.minimum_movie_runtime
            excluded_categories = viewer.profile.excluded_categories
        favorite = bool(entry and entry.favorite) or favorite_id is not None
        for friend in row.title_friends or ():
            score = effective_score(friend['rating_mode'], friend['manual_score'], friend['season_scores'])
            if score is not None:
                friends.append({
                    "id": friend['id'], "username": friend['username'], "display_name": friend['display_name'],
                    "has_avatar": bool(friend['has_avatar']), "score": score, "status": friend['status'],
                })
        friends.sort(key=lambda person: (-person['score'], (person['display_name'] or person['username']).casefold()))
    seasons = await detail_seasons(db, media, viewer, include_episodes=episodes, background_tasks=background_tasks)
    from core.media_details import screen_work, work_details
    from core.media_credits import credit_delivery
    from core.media_related import catalogue_related, deliver_screen_related, screen_related_candidates
    from core.countries import screen_countries
    from core.screen_primary import screen_primary, snapshot_status
    from core.tracking_metadata import SeriesReleaseRows
    title_docs = getattr(row, 'title_docs', None) or {}
    model = movie_read_model if media.media_type == MediaType.movie else series_read_model
    release_rows = SeriesReleaseRows(media) if model is series_read_model and not episodes else None
    if use_release_index and release_rows is not None and (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
        release_entry = title_docs.get('series_release')
        if release_entry is not None:
            release_rows = series_release_index.PreparedReleaseRows(media, release_entry['payload'])
        else:
            series_release_index.schedule(background_tasks, db.bind, media.id)
    use_prepared = model.enabled()
    if use_prepared:
        if model.read is not model._DEFAULT_READ:
            document = await model.read(db, media.id, lambda: catalog_access(db, viewer))
        else:
            doc_entry = title_docs.get('movie_detail' if model is movie_read_model else 'series_detail')
            document = Document(doc_entry['payload'], doc_entry['revision'], False) if doc_entry is not None else None
    else:
        document = None
    artwork = {}
    if document:
        credit_readiness = document.payload['credit_readiness']
        if model is series_read_model:
            details, primary, primary_status, artwork = await series_read_model.unpack(db, media, document,
                release_rows=release_rows)
        else:
            details, primary, primary_status, artwork = movie_read_model.unpack(document)
    else:
        work = await screen_work(db, media)
        primary, primary_status = await screen_primary(db, media, work, release_rows=release_rows)
        # The signed-in page already loads People progressively. A local
        # title and its artwork can paint before that projection completes.
        include_people = not (model is movie_read_model and use_prepared and viewer and not episodes)
        details = await work_details(db, work, include_people=include_people, include_related=False)
        credit_readiness = await credit_delivery(db, media, work) if viewer and include_people else {}
    cutoff = credit_readiness.get('ready_until')
    details['credits_pending'] = bool(viewer and snapshot_status(datetime.fromisoformat(cutoff) if cutoff else None)['pending'])
    extension_cutoff = credit_readiness.get('extension_ready_until')
    details['credits_extension_pending'] = bool(viewer and credit_readiness.get('extension') and
        snapshot_status(datetime.fromisoformat(extension_cutoff) if extension_cutoff else None)['pending'])
    details['countries'] = details.get('countries') or screen_countries(media.tmdb_data or {})['countries']
    result_policy = result_filter_values(minimum_runtime, excluded_categories)
    related_entry = title_docs.get('screen_related') if use_related else None
    cards = related_entry['payload'] if related_entry is not None else None
    if cards is None:
        graph = await catalogue_related(db, details.get('catalogue_id'), media.media_type.value, all_candidates=True)
        cards = await screen_related_candidates(db, media, graph)
        if use_related:
            related_read_model.schedule(background_tasks, db.bind, media_id)
    details = await deliver_screen_related(db, media, details, cards, show_anime=show_anime, **result_policy)
    from core.media_images import screen_images
    details.update(screen_images(media, details))
    # Keep backdrop URLs and readiness from the same observation on the media row.
    details.update({field: artwork[field] for field in ('poster', 'artwork_preview') if field in artwork})
    details['character_status'] = character_readiness(media, details.get('catalogue_id'))
    from core.external_scores import effective_mdblist_key, scores_are_fresh
    scores_due = bool(viewer and media.tmdb_id and not scores_are_fresh(media))
    if scores_due and scores_configured is None:
        scores_configured = bool(await effective_mdblist_key(db, viewer.id))
    details['scores_pending'] = scores_due and bool(scores_configured)
    editor_entry = tracking_projection.entry_data(entry, media, True, favorite=favorite) if entry else None
    from core.tracking_editor import progress_context
    progress = await progress_context(db, media, editor_entry, release_rows=release_rows) if not episodes else {}
    if use_prepared and not document:
        movie_read_model.schedule(background_tasks, db.bind, media.id, media.media_type)
    media_fields = tracking_projection.media_data(media)
    return {**media_fields, **details, **primary, **progress,
            'tmdb_score': media_fields['tmdb_score'] or primary.get('tmdb_score'),
            'primary': primary, 'primary_status': primary_status, "favorite": favorite, "entry": editor_entry,
            "seasons": seasons, 'episodes_loaded': episodes, "friends": friends,
            "friends_average": sum(f["score"] for f in friends) / len(friends) if friends else None}


@router.get('/title/{media_id}/related')
@reader
async def title_related(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                        viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.media_details import screen_work
    from core.media_related import catalogue_related, fill_screen_related, screen_related
    key = await settings_store.get_user_tmdb_key(db, viewer.id)
    await fill_screen_related(db, media, key)
    work = await screen_work(db, media)
    data = await screen_related(db, media, await catalogue_related(db, work.id if work else None, media.media_type.value,
        all_candidates=True),
        **(await result_filters(db, viewer)))
    if not key:
        data['related_status'] = {'state':'unavailable','retry_after':0,'error':'missing_key'}
    return data


@router.get('/title/{media_id}/episode-images')
@reader
async def title_episode_images(media_id: Annotated[int, Path(gt=0)],
                               db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                               viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    await catalog_access(db, viewer)
    media = await db.get(Media, media_id)
    if not media or media.media_type != MediaType.series:
        raise HTTPException(404, 'Series not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Series not found')
    from core.episode_stills import resolve_missing_stills
    from core.tracking_metadata import episodes_missing_stills
    missing = await episodes_missing_stills(db, media)
    if not missing:
        return {'images': {}}
    tvdb_id = media.tvdb_id
    if not tvdb_id and media.tmdb_id:
        tvdb_id = (await db.execute(select(Show.tvdb_id).where(Show.tmdb_id == media.tmdb_id))).scalars().first()
    images = await resolve_missing_stills(
        db,
        media,
        missing,
        viewer=viewer,
        tvdb_id=tvdb_id,
        get_tvdb_key=settings_store.get_user_tvdb_key,
        get_tmdb_key=settings_store.get_user_tmdb_key,
    )
    return {'images': images}


@router.get('/title/{media_id}/social')
@reader
async def title_social(media_id: Annotated[int, Path(gt=0)],
                       db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    from core import activity_cards, activity_feed
    from core.activity_ratings import attach_series_ratings

    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    followed = select(Follow.following_id).where(Follow.follower_id == viewer.id)
    visible = or_(User.id == viewer.id, (User.id.in_(followed)) & (UserProfileData.privacy_level == PrivacyLevel.public))
    entries = (await db.execute(select(TrackedEntry, User, UserProfileData)
        .join(User, User.id == TrackedEntry.user_id)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where(TrackedEntry.media_id == media_id, visible))).all()
    people = [{'id': user.id, 'username': user.username,
               'display_name': profile.display_name if profile else user.username,
               'has_avatar': bool(profile and profile.avatar_path), 'status': entry.status,
               'score': effective_score(entry.rating_mode, entry.manual_score, entry.season_scores),
               'self': user.id == viewer.id}
              for entry, user, profile in entries]
    status_rank = {status: rank for rank, status in enumerate(('completed', 'watching', 'paused', 'dropped', 'planning'))}
    people.sort(key=lambda person: (status_rank.get(person['status'], len(status_rank)), person['score'] is None, -(person['score'] or 0), not person['self'], (person['display_name'] or person['username']).casefold()))
    activities = None
    if activity_cards.enabled():
        activities, _ = await activity_feed.read(db, viewer_id=viewer.id, owner_id=viewer.id,
            screen=True, games=False, title=(media.media_type.value, media_id), limit=30, ratings=False)
        if activities:
            details = tracking_projection.media_data(media)
            for card in activities:
                card['media'] = {**details, 'poster': card['media']['poster']}
    if activities is None:
        activity_rows = (await db.execute(select(TrackingActivity, Media, User, UserProfileData)
            .join(Media, Media.id == TrackingActivity.media_id)
            .join(User, User.id == TrackingActivity.user_id)
            .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
            .where(TrackingActivity.media_id == media_id, TrackingActivity.user_id == viewer.id)
            .order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()).limit(60))).all()
        activities = tracking_projection.activity_data(activity_rows, include_user=True, limit=30)
    following_rows = await activity_feed.screen_title_sources(db, viewer_id=viewer.id,
        kind=media.media_type.value, media_id=media_id) if activity_cards.enabled() else None
    if following_rows is None:
        # Keep at most three candidates per person: later status changes must
        # neither hide a season milestone nor drown it in episode/rating traffic.
        allowed = select(User.id).outerjoin(UserProfileData, UserProfileData.user_id == User.id).where(
            User.id.in_(followed), User.id != viewer.id, UserProfileData.privacy_level == PrivacyLevel.public,
        )
        payload = TrackingActivity.payload
        status_event = payload['status_changed'].as_boolean().is_(True) & (
            TrackingActivity.status.in_(('completed', 'dropped', 'paused', 'planning')) |
            ((TrackingActivity.status == 'watching') & payload['started_watching'].as_boolean().is_(True))
        )
        season_event = func.jsonb_array_length(payload['finished_seasons']) > 0
        milestone = case((status_event & (TrackingActivity.status == 'completed'), 'completed'),
                         (season_event, 'season'), else_='status')
        ranked = select(TrackingActivity.id, func.row_number().over(
            partition_by=(TrackingActivity.user_id, milestone),
            order_by=(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()),
        ).label('rank')).where(
            TrackingActivity.media_id == media_id, TrackingActivity.user_id.in_(allowed),
            or_(status_event, season_event),
        ).subquery()
        following_rows = (await db.execute(select(TrackingActivity, User, UserProfileData)
            .join(ranked, (ranked.c.id == TrackingActivity.id) & (ranked.c.rank == 1))
            .join(User, User.id == TrackingActivity.user_id)
            .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
            .order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()))).all()
    following_activities = tracking_projection.following_title_activity(following_rows, media)
    await attach_series_ratings(db, [*activities, *following_activities], entries=(entry for entry, _, _ in entries))
    return {'type': media.media_type.value, 'people': people,
            'activities': activities, 'following_activities': following_activities}


@router.get('/title/{media_id}/people')
@reader
async def title_people(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)],
                       characters: Annotated[bool, Query()] = False,
                       background_tasks: BackgroundTasks = None) -> dict:
    media = await db.get(Media, media_id, options=[undefer(Media.screen_character_observation)])
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.media_credits import fill_screen_credits
    from core.screen_character_art import character_readiness, fill_character_art
    from core.media_details import screen_work, work_details
    from core import movie_read_model, series_read_model
    from core.screen_primary import screen_primary, snapshot_status
    model = movie_read_model if media.media_type == MediaType.movie else series_read_model
    use_prepared = model.enabled()
    authorize = lambda: catalog_access(db, viewer)
    document = await model.read(db, media_id, authorize) if use_prepared else None
    observation = document.payload['credit_readiness'] if document else {}
    cutoff = observation.get('ready_until')
    extension_cutoff = observation.get('extension_ready_until')
    credits_current = (cutoff and not snapshot_status(datetime.fromisoformat(cutoff))['pending'] and
        (not observation.get('extension') or
         extension_cutoff and not snapshot_status(datetime.fromisoformat(extension_cutoff))['pending']))
    credits = 'cached' if credits_current else await fill_screen_credits(db, media, viewer.id)
    if credits == 'updated' and use_prepared:
        await db.refresh(media, attribute_names=['screen_character_observation'])
        document = await model.read(db, media_id, authorize)
    status = None
    if characters:
        work_id = document.payload['details'].get('catalogue_id') if document else None
        status = character_readiness(media, work_id)
        if status['pending']:
            status = await fill_character_art(db, media, viewer.id)
            document = await model.read(db, media_id, authorize) if use_prepared else None
    if document:
        if model is series_read_model:
            details, primary, readiness, _ = await series_read_model.unpack(db, media, document)
        else:
            details, primary, readiness, _ = movie_read_model.unpack(document)
    else:
        work = await screen_work(db, media)
        details = await work_details(db, work, extras=False)
        primary, readiness = await screen_primary(db, media, work)
        if use_prepared and background_tasks is not None:
            movie_read_model.schedule(background_tasks, db.bind, media_id, media.media_type)
    primary_status = ({'state': 'deferred', 'pending': True, 'error': 'unavailable', 'retry_after': 60}
        if credits in ('failed', 'deferred') or (readiness['pending'] and credits != 'unavailable')
        else {'state': 'unavailable' if credits == 'unavailable' else 'ready', 'pending': False})
    return {'people': details['people'], 'organizations': details['organizations'], 'credits_status': credits,
            'character_status': status or character_readiness(media, details.get('catalogue_id')),
            'primary': primary, 'primary_status': primary_status}


@router.get('/title/{media_id}/scores')
@reader
async def title_scores(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.external_scores import refresh_score_status
    state = await refresh_score_status(db, media, viewer.id)
    values = {key: value for key, value in tracking_projection.media_data(media).items()
              if key in ('imdb_score', 'rt_critic_score', 'rt_audience_score', 'external_scores_updated_at')}
    return {**values, 'score_status': state}


@router.get('/title/{media_id}/background')
@reader
async def title_background(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                           viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    await catalog_access(db,viewer)
    media=await db.get(Media,media_id)
    if not media or media.media_type not in (MediaType.movie,MediaType.series):raise HTTPException(404,'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):raise HTTPException(404,'Title not found')
    from core.media_images import fill_screen_backdrop,screen_backdrop
    key=await settings_store.get_user_tmdb_key(db,viewer.id if viewer else None)
    await fill_screen_backdrop(db,media,key)
    data=screen_backdrop(media)
    if not key and data['background_status']['state']=='pending':data['background_status']={'state':'unavailable','error':'missing_key','retry_after':0}
    elif not media.tmdb_id and data['background_status']['state']=='pending':data['background_status']={'state':'unavailable','error':'missing_identity','retry_after':0}
    return data


@router.get('/title/{media_id}/artwork-preview')
@reader
async def title_artwork_preview(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                                viewer: Annotated[User | None, Depends(get_optional_user_or_api_key)]) -> dict:
    await catalog_access(db,viewer)
    media=await db.get(Media,media_id)
    if not media or media.media_type not in (MediaType.movie,MediaType.series):raise HTTPException(404,'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):raise HTTPException(404,'Title not found')
    from core.media_images import fill_artwork_preview,screen_artwork_preview
    viewer_id=viewer.id if viewer else -1
    key=await settings_store.get_user_tmdb_key(db,viewer.id if viewer else None)
    tvdb_key=await settings_store.get_user_tvdb_key(db,viewer_id)
    await fill_artwork_preview(db,media,key,tvdb_key)
    data=screen_artwork_preview(media)
    if not tvdb_key:data['preview_status']={'state':'unavailable'}
    return data


@router.get('/title/{media_id}/images')
@reader
async def title_images(media_id: Annotated[int, Path(gt=0)], db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                       viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if tracking_projection.is_anime(media) and not await anime_is_visible(db):
        raise HTTPException(404, 'Title not found')
    from core.media_images import fill_screen_images, screen_images
    key = await settings_store.get_user_tmdb_key(db, viewer.id)
    tvdb_key = await settings_store.get_user_tvdb_key(db, viewer.id)
    await fill_screen_images(db, media, key, tvdb_key)
    data = screen_images(media, {}, allow_stale=not tvdb_key)
    if not tvdb_key:
        data['image_status'] = {'state': 'unavailable', 'error': 'missing_key', 'retry_after': 0}
    return data


@router.post('/title/{media_id}/refresh-episodes')
async def refresh_episodes(media_id: int, db: AsyncSession = Depends(get_db, scope="function"), viewer: User = Depends(get_current_user)):
    from core.series_read_model import enabled
    from core.tracking_metadata import hydrate_tracking_episodes
    media = await db.get(Media, media_id)
    if not media or media.media_type != MediaType.series:
        raise HTTPException(404, 'Series not found')
    key = await settings_store.get_user_tmdb_key(db, viewer.id)
    tvdb_key = await settings_store.get_user_tvdb_key(db, viewer.id)
    if not key and not tvdb_key:
        raise HTTPException(409, 'Add a metadata provider key in Settings, or ask your administrator, to load episodes')
    try:
        count = await hydrate_tracking_episodes(db, media, key, tvdb_key, force=enabled())
        await db.commit()
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc))
    except Exception:
        await db.rollback()
        raise HTTPException(502, 'Unable to refresh episode metadata; existing history was preserved')
    return {'episodes': count}


async def released_episodes(db, media):
    from core.tracking_metadata import released_episodes as load_released_episodes
    return await load_released_episodes(db, media)


class SeasonProgressPatch(BaseModel):
    watched: bool
    confirm_rollback: bool = False


class EpisodeProgressPatch(BaseModel):
    model_config = {'extra':'forbid'}
    watched: bool
    confirm_rollback: bool = False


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


@router.patch('/entry/{media_id}/episode/{episode_id}')
async def save_episode_progress(media_id: Annotated[int, Path(gt=0)], episode_id: Annotated[int, Path(gt=0)],
        body: EpisodeProgressPatch, background_tasks: BackgroundTasks,
        db: Annotated[AsyncSession, Depends(get_db, scope="function")], viewer: Annotated[User, Depends(get_current_user)]) -> dict:
    return await _save_entry(media_id, EntryPatch(confirm_rollback=body.confirm_rollback), background_tasks, db, viewer,
        episode_change=(episode_id, body.watched), preserve_status=True, direct_episode=True)


@router.patch('/entry/{media_id}/season/{season_number}')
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


@router.patch("/entry/{media_id}")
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
            raise HTTPException(409, 'Confirm deletion of this season’s tracking history.')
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


@router.get("/delivery/{job_id}")
async def tracking_delivery_status(job_id: int, db: AsyncSession = Depends(get_db, scope="function"),
                                   viewer: User = Depends(get_tracking_write_user)):
    job = (await db.execute(select(TrackingDeliveryJob).where(
        TrackingDeliveryJob.id == job_id,
        TrackingDeliveryJob.user_id == viewer.id,
    ))).scalar_one_or_none()
    if job is None:
        raise HTTPException(404, "Delivery job not found")
    return {
        "id": job.id,
        "media_id": job.media_id,
        "state": job.state,
        "changes": job.changes,
        "detail": job.detail,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


@router.get("/activity")
async def activity(db: Annotated[AsyncSession, Depends(get_db, scope="function")],
                   viewer: Annotated[User, Depends(get_current_user)], cursor: str | None = None) -> dict:
    from core.activity_ratings import attach_series_ratings

    followed = select(Follow.following_id).where(Follow.follower_id == viewer.id)
    watermark = datetime.now(timezone.utc).replace(tzinfo=None)
    query = (select(TrackingActivity, Media, User, UserProfileData).join(Media, Media.id == TrackingActivity.media_id)
        .join(User, User.id == TrackingActivity.user_id).outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where((User.id.in_(followed)) & (UserProfileData.privacy_level == PrivacyLevel.public)))
    incremental = cursor is not None
    if incremental:
        after_at, after_id = decode_activity_cursor(cursor)
        query = query.where(or_(
            TrackingActivity.created_at > after_at,
            (TrackingActivity.created_at == after_at) & (TrackingActivity.id > after_id),
        )).order_by(TrackingActivity.created_at.asc(), TrackingActivity.id.asc()).limit(61)
    else:
        query = query.order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()).limit(60)
    rows = (await db.execute(query)).all()
    has_more = incremental and len(rows) > 60
    if has_more:
        rows = rows[:60]
    if not await anime_is_visible(db):rows=[row for row in rows if not tracking_projection.is_anime(row[1])]
    presentation_rows = list(reversed(rows)) if incremental else rows
    if has_more and rows:
        next_cursor = encode_activity_cursor(rows[-1][0].created_at, rows[-1][0].id)
    else:
        next_cursor = encode_activity_cursor(watermark, 0)
    cards = tracking_projection.activity_data(presentation_rows, include_user=True, limit=60)
    await attach_series_ratings(db, cards)
    return {"results":cards,"cursor":next_cursor,"has_more":has_more}

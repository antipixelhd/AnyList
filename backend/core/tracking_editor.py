"""Viewer-owned editor snapshots, loaded in batches without provider requests."""

from sqlalchemy import and_, case, func, inspect, or_, select, true, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Bundle

from core.media_images import screen_backdrop
from core.tracking_rules import effective_score
from models import Collection, CollectionFile, Media, MediaServerConnection
from models.base import CollectionSource
from models.streaming_library import StreamingLibraryIntent
from models.tracking import MediaFavorite, TrackedEntry


def editor_library_available(viewer_id):
    return select(MediaServerConnection.id).where(
        MediaServerConnection.user_id == viewer_id,
        MediaServerConnection.type.in_(('stremio', 'nuvio', 'jellyfin'))).exists()


def editor_window(viewer_id, media_on, *, source=None):
    """Read the visible Screen editor overlay with one account-scoped statement."""
    media, entry, favorite = Media, TrackedEntry, MediaFavorite
    intent = StreamingLibraryIntent
    account = select(editor_library_available(viewer_id).label('library_available')).subquery()
    observed = select(Collection.media_id).join(CollectionFile, CollectionFile.collection_id == Collection.id).where(
        Collection.user_id == viewer_id, Collection.media_id == media.id,
        (CollectionFile.source.in_((CollectionSource.stremio, CollectionSource.nuvio)) | CollectionFile.library_member.is_(True)),
        CollectionFile.connection_id.is_not(None)).correlate(media).exists()
    context = account if source is None else source.join(account, true())
    # Keep large provider descriptions, credits and release payloads out of card reads.
    metadata = func.jsonb_each(case((func.jsonb_typeof(media.tmdb_data) == 'object', media.tmdb_data))
                              ).table_valued('key', 'value')
    artwork = select(func.jsonb_object_agg(metadata.c.key, metadata.c.value, type_=JSONB)).where(
        metadata.c.key.in_(('external_ids', 'imdb_id', '_anylist_backdrop', '_anylist_images', '_anylist_artwork_preview'))
    ).correlate(media).scalar_subquery()
    card_media = Bundle('card_media', media.id, media.media_type, media.tmdb_id, media.imdb_id,
                        media.release_date, media.poster_path, media.backdrop_path, artwork.label('tmdb_data'))
    return select(card_media, entry, favorite.media_id.is_not(None), account.c.library_available,
        case((account.c.library_available, func.coalesce(intent.desired, observed)), else_=False)).select_from(
        context.outerjoin(media, media_on)
        .outerjoin(entry, and_(entry.user_id == viewer_id, entry.media_id == media.id))
        .outerjoin(favorite, and_(favorite.user_id == viewer_id, favorite.media_id == media.id))
        .outerjoin(intent, and_(account.c.library_available, intent.user_id == viewer_id, intent.media_id == media.id)))


async def attach_contributor_editor_context(db, viewer, results, *, summary=None, bindings=None, local_only=False, include_background=False):
    if not viewer or (not results and summary is None):
        return
    ids = {work['id'] for work in results if work.get('id')}
    condition = Media.id.in_(ids)
    if not local_only:
        external = {(work['type'], work['tmdb_id']) for work in results if work.get('tmdb_id')}
        condition = or_(condition, tuple_(Media.media_type, Media.tmdb_id).in_(external))
    statement = editor_window(viewer.id, condition, source=summary).order_by(Media.id)
    if summary is not None:
        statement = statement.add_columns(summary.c.list_count)
    rows = (await db.execute(statement, bindings)).all()
    by_id, by_external = {}, {}
    for cached, entry, favorite, _, desired, *_ in rows:
        if cached.id is None:
            continue
        by_id[cached.id] = (cached, entry, favorite, desired)
        by_external[cached.media_type.value, cached.tmdb_id] = (cached, entry, favorite, desired)
    available = rows[0][3]
    for work in results:
        matched = by_id.get(work.get('id'))
        if matched is None and not local_only:
            matched = by_external.get((work['type'], work.get('tmdb_id')))
        cached, entry, favorite, desired = matched or (None, None, False, False)
        apply_editor_context(work, cached, entry, favorite, available=available, desired=desired, include_background=include_background)
    if summary is not None:
        return rows[0].list_count


async def progress_context(db, media, entry, *, release_rows=None):
    """Read cached progress positions without episode descriptions/artwork payloads."""
    if media.media_type.value != 'series' or not (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
        return {}
    from core.tracking_metadata import SeriesReleaseRows
    release_rows = release_rows or SeriesReleaseRows(media)
    positions = [f'S{season}E{episode}' for season, episode in await release_rows.positions(db)]
    if entry is not None:
        entry['released_episodes'] = len(positions)
        progress = entry.get('progress') or 0
        entry['season_position'] = positions[progress - 1] if 0 < progress <= len(positions) else None
    return {'released_episodes': len(positions), 'progress_positions': positions}


async def attach_editor_context(db, viewer, results, *, media_rows=None, tracked_rows=None):
    if not viewer or not results:
        return
    # Browse may commit before attaching the private overlay. The request user
    # can therefore be expired, so use its identity tuple instead of triggering
    # an implicit async refresh while building a read-only response.
    inspected_viewer = inspect(viewer, raiseerr=False)
    viewer_id = (inspected_viewer.identity[0] if inspected_viewer and inspected_viewer.identity
                 else getattr(viewer, "id", None))
    if viewer_id is None:
        return
    ids = {row["id"] for row in results if row.get("id")}
    external = {(row["type"], row["tmdb_id"]) for row in results if row.get("tmdb_id")}
    media = media_rows if media_rows is not None else (await db.execute(select(Media).where(or_(
        Media.id.in_(ids), tuple_(Media.media_type, Media.tmdb_id).in_(external),
    )))).scalars().all()
    by_id = {row.id: row for row in media}
    by_external = {(row.media_type.value, row.tmdb_id): row for row in media}
    ids = set(by_id)
    # Owner list rows already contain the viewer's authoritative tracking and favorites.
    if tracked_rows is None:
        entries = {row.media_id: row for row in (await db.execute(select(TrackedEntry).where(
            TrackedEntry.user_id == viewer_id, TrackedEntry.media_id.in_(ids),
        ))).scalars().all()} if ids else {}
        favorites = set(await db.scalars(select(MediaFavorite.media_id).where(
            MediaFavorite.user_id == viewer_id, MediaFavorite.media_id.in_(ids)))) if ids else set()
        tracked_rows = {media_id: (entries.get(media_id), media_id in favorites) for media_id in ids}
    available = bool((await db.execute(select(MediaServerConnection.id).where(
        MediaServerConnection.user_id == viewer_id,
        MediaServerConnection.type.in_(("stremio", "nuvio", "jellyfin")),
    ).limit(1))).first())
    intents, observed = {}, set()
    if available and ids:
        intents = dict((await db.execute(select(
            StreamingLibraryIntent.media_id, StreamingLibraryIntent.desired,
        ).where(StreamingLibraryIntent.user_id == viewer_id,
                StreamingLibraryIntent.media_id.in_(ids)))).all())
        observed = set((await db.execute(select(Collection.media_id).join(
            CollectionFile, CollectionFile.collection_id == Collection.id,
        ).where(Collection.user_id == viewer_id, Collection.media_id.in_(ids),
                (CollectionFile.source.in_((CollectionSource.stremio, CollectionSource.nuvio)) | CollectionFile.library_member.is_(True)),
                CollectionFile.connection_id.isnot(None)))).scalars().all())
    for row in results:
        cached = by_id.get(row.get("id")) or by_external.get((row["type"], row.get("tmdb_id")))
        identifier = cached.id if cached else row.get('id')
        entry, favorite = tracked_rows.get(identifier, (None, False))
        apply_editor_context(row, cached, entry, favorite, available=available,
                             desired=intents.get(identifier, identifier in observed),
                             include_background=media_rows is not None)


def apply_editor_artwork(row, cached, *, include_background):
    if cached is not None and cached.id is not None:
        row["id"] = cached.id
        background = screen_backdrop(cached)
        row["backdrop"] = background["backdrop"]
        if include_background:
            if background["backdrop_fallbacks"]:
                row["backdrop_fallbacks"] = background["backdrop_fallbacks"]
            status = background["background_status"]
            row["background_status"] = {key: value for key, value in status.items() if value}
        row["poster"] = row.get("poster") or cached.poster_path


def apply_editor_context(row, cached, entry, favorite, *, available, desired, include_background):
    apply_editor_artwork(row, cached, include_background=include_background)
    row['favorite'] = favorite or bool(entry and entry.favorite)
    row["entry"] = {
        "status": entry.status, "progress": entry.progress,
        "manual_score": entry.manual_score, "rating_mode": entry.rating_mode,
        "score": effective_score(entry.rating_mode, entry.manual_score, entry.season_scores),
        "season_scores": entry.season_scores, "favorite": row['favorite'],
        "start_date": entry.start_date, "finish_date": entry.finish_date,
        "rewatch_count": entry.rewatch_count, "notes": entry.notes,
    } if entry else None
    row["list_status"] = entry.status if entry else None
    row["score"] = row["entry"]["score"] if entry else None
    row["rating_mode"] = entry.rating_mode if entry else "manual"
    row["editor_library"] = {
        "available": available,
        "desired": desired,
    }

"""Compact inputs and display metrics for the profile Overview shelves."""

from collections import Counter

from sqlalchemy import case, or_, select, true

from core import profile_documents
from core.read_models import DocumentKey, Source, current_profile_document
from core.tracking_access import authorize_profile_context, profile_context_query
from core.tracking_projection import media_genres
from core.tracking_rules import effective_score
from models import GlobalSettings, Media, Show, WatchEvent
from models.games import GameEntry
from models.base import MediaType
from models.tracking import TrackedEntry


NAMESPACE = 'profile_overview'
VERSION = 2
MAX_DEPENDENCIES = 20_000


def enabled():
    return True


async def read(db, background, username, viewer):
    query = profile_context_query(username, viewer)
    query = with_summary(query, true())
    row = (await db.execute(query)).one_or_none()
    authorize_profile_context(row, viewer)
    return await resolve(db, background, row, True)


def with_summary(query, include, *, identity_sql='CAST(users.id AS text)'):
    document = current_profile_document(NAMESPACE, 'summary', VERSION, identity_sql=identity_sql)
    metrics = case((GlobalSettings.show_anime.is_(True), document.c.payload['visible']),
                   else_=document.c.payload['filtered'])
    return query.outerjoin(document, include).add_columns(
        metrics.label('summary'), document.c.payload.is_not(None).label('summary_prepared'),
    )


async def resolve(db, background, row, prepared):
    payload = row.summary if prepared else None
    if payload is not None:
        return payload
    metrics_inputs, _ = await inputs(db, row.id)
    if prepared and not row.summary_prepared:
        background.add_task(build, db.bind, row.id)
    return project(*metrics_inputs, show_anime=row.show_anime)


async def build(engine, owner_id):
    key = DocumentKey(NAMESPACE, str(owner_id), 'summary', VERSION)

    async def load(db):
        metrics_inputs, sources = await inputs(db, owner_id)
        owner_source = Source('profile_summary', owner_id)
        if len(sources) >= MAX_DEPENDENCIES:
            return {'visible': None, 'filtered': None}, [owner_source]
        payload = {
            'visible': project(*metrics_inputs, show_anime=True),
            'filtered': project(*metrics_inputs, show_anime=False),
        }
        return payload, [owner_source, *sources]

    await profile_documents.build(engine, owner_id, key, load)


async def inputs(db, owner_id):
    data = Media.tmdb_data
    entries = (await db.execute(select(
        Media.id, Media.media_type, Media.tmdb_id, Media.tvdb_id, Media.is_anime,
        TrackedEntry.status, TrackedEntry.rating_mode, TrackedEntry.manual_score, TrackedEntry.season_scores,
        data['genres'].label('genres'),
    ).join(Media, Media.id == TrackedEntry.media_id).where(TrackedEntry.user_id == owner_id))).all()
    events = (await db.execute(select(
        Media.id, Media.media_type, Media.show_id, Media.runtime, WatchEvent.play_count,
    ).join(Media, Media.id == WatchEvent.media_id).where(
        WatchEvent.user_id == owner_id, WatchEvent.completed.is_(True), WatchEvent.watched_at.is_not(None),
    ))).all()
    planning_series = [row for row in entries if row.status == 'planning' and row.media_type == MediaType.series]
    tmdb_ids = {row.tmdb_id for row in planning_series if row.tmdb_id}
    tvdb_ids = {row.tvdb_id for row in planning_series if row.tvdb_id}
    shows = (await db.execute(select(Show.id, Show.tmdb_id, Show.tvdb_id).where(
        or_(Show.tmdb_id.in_(tmdb_ids), Show.tvdb_id.in_(tvdb_ids)),
    ))).all() if tmdb_ids or tvdb_ids else []
    games = (await db.execute(select(GameEntry.status, GameEntry.score, GameEntry.total_seconds).where(
        GameEntry.user_id == owner_id,
    ))).all()
    sources = {Source('media', row.id) for row in entries + events}
    sources.update(Source('profile_summary_tmdb_show', identifier) for identifier in tmdb_ids)
    sources.update(Source('profile_summary_tvdb_show', identifier) for identifier in tvdb_ids)
    return (entries, events, shows, games), sources


def project(entries, events, shows, games, *, show_anime):
    if not show_anime:
        entries = [row for row in entries if not row.is_anime]
    result = {}
    for kind, watched_kind in ((MediaType.movie, MediaType.movie), (MediaType.series, MediaType.episode)):
        listed = [row for row in entries if row.media_type == kind and row.status != 'planning']
        planning = [row for row in entries if row.media_type == kind and row.status == 'planning']
        excluded_titles = {row.id for row in planning}
        tmdb_ids = {row.tmdb_id for row in planning if row.tmdb_id}
        tvdb_ids = {row.tvdb_id for row in planning if row.tvdb_id}
        excluded_shows = {row.id for row in shows if row.tmdb_id in tmdb_ids or row.tvdb_id in tvdb_ids}
        genres = Counter(genre for row in listed for genre in media_genres(row._mapping))
        scores = [float(score) for row in listed
                  if (score := effective_score(row.rating_mode, row.manual_score, row.season_scores))]
        minutes = sum((row.runtime or 0) * max(row.play_count or 1, 1) for row in events
                      if row.media_type == watched_kind and (
                          row.id not in excluded_titles if kind == MediaType.movie else row.show_id not in excluded_shows))
        result[kind.value] = {
            'current': {'total': len([row for row in entries if row.media_type == kind])},
            'viewing': {'estimated_watch_minutes': minutes},
            'scores': {'average': round(sum(scores) / len(scores), 1) if scores else None},
            'genres': [{'genre': genre, 'count': count}
                       for genre, count in sorted(genres.items(), key=lambda item: (-item[1], item[0]))],
        }
    scores = [float(row.score) for row in games if row.score]
    result['game'] = {
        'current': {'total': len(games)},
        'viewing': {'estimated_watch_minutes': sum(row.total_seconds or 0 for row in games) / 60},
        'scores': {'average': round(sum(scores) / len(scores), 1) if scores else None},
        'genres': [],
    }
    return result

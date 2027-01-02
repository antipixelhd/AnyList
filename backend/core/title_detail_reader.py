"""Shared movie and series detail readers for tracking and page-context routes."""

from datetime import datetime
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import String, bindparam, case, column, func, literal, or_, select, text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased, undefer

from core import tracking_projection
from core.catalog_search import media_is_world_premiere, result_filter_values
from core.episode_release import EpisodeRelease
from core import settings_store
from core.tracking_access import catalog_access
from core.tracking_rules import effective_score
from models import (
    Collection, CollectionFile, Follow, GlobalSettings, Media, User, UserProfileData,
    UserSettings, WatchEvent,
)
from models.base import CollectionSource, MediaType, PrivacyLevel
from models.tracking import MediaFavorite, TrackedEntry
from models.streaming_library import StreamingLibraryIntent


async def detail_seasons(
    db, media, viewer, *, include_episodes=True, background_tasks=None, season_inputs=None, release=None,
):
    from core import series_read_model

    if media.media_type == MediaType.series:
        return await series_read_model.seasons(
            db, media, viewer, include_episodes=include_episodes,
            background_tasks=background_tasks, season_inputs=season_inputs, release=release,
        )
    seasons = [dict(s) for s in (media.tmdb_data or {}).get('seasons', [])]
    if not include_episodes:
        return [{**season, 'episodes': [], 'released_count': None, 'watched_count': 0} for season in seasons]
    from core.tracking_metadata import released_episodes as catalogue_episodes

    all_episodes = await catalogue_episodes(db, media, include_unreleased=True) if media.media_type == MediaType.series else []
    release = EpisodeRelease(media.tvdb_air_schedule)
    released_ids = {
        episode.id for episode in all_episodes
        if release.is_released(episode.release_date, (episode.tmdb_data or {}).get('tracking_import_released'))
    }
    watched = set()
    if viewer and all_episodes:
        watched = set((await db.execute(select(WatchEvent.media_id).where(
            WatchEvent.user_id == viewer.id,
            WatchEvent.media_id.in_([e.id for e in all_episodes]),
            WatchEvent.completed.is_(True),
        ))).scalars())
    for season in seasons:
        season_episodes = [e for e in all_episodes if e.season_number == season.get('season_number')]
        released = [e for e in season_episodes if e.id in released_ids]
        season['released_count'] = len(released) if (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at') else None
        season['watched_count'] = sum(e.id in watched for e in released)
        season['episodes'] = [{
            'id': episode.id, 'episode_number': episode.episode_number,
            'title': episode.title, 'air_date': episode.release_date, 'runtime': episode.runtime,
            'air_at': air_at.isoformat() if (air_at := release.air_at(episode.release_date)) else None,
            'image': episode.poster_path or (episode.tmdb_data or {}).get('still_path'),
            'watched': episode.id in watched, 'released': episode.id in released_ids,
        } for episode in season_episodes]
    return seasons


def ram_cached_title_docs(db, media_id: int, *, episodes: bool = False) -> dict | None:
    """Return push-fresh public title read-model docs from RAM without SQL when all are hot."""
    from core import movie_read_model, read_model_ram, related_read_model, series_release_index

    if not read_model_ram.enabled():
        return None
    swr_ok = _title_swr_enabled()
    rel_key = related_read_model.document_key(False, media_id)
    rel_hit = read_model_ram.get_push_fresh_document(
        db, rel_key.namespace, rel_key.identity, rel_key.variant, rel_key.schema_version,
    )
    if rel_hit is None or (rel_hit[2] and not swr_ok):
        return None

    mkey = movie_read_model.screen_key(media_id, MediaType.movie)
    movie_hit = read_model_ram.get_push_fresh_document(
        db, mkey.namespace, mkey.identity, mkey.variant, mkey.schema_version,
    )
    if movie_hit is not None:
        if movie_hit[2] and not swr_ok:
            return None
        return {
            'movie_detail': {'payload': movie_hit[0], 'revision': movie_hit[1], 'stale': bool(movie_hit[2])},
            'screen_related': {'payload': rel_hit[0], 'revision': rel_hit[1], 'stale': bool(rel_hit[2])},
        }

    skey = movie_read_model.screen_key(media_id, MediaType.series)
    series_hit = read_model_ram.get_push_fresh_document(
        db, skey.namespace, skey.identity, skey.variant, skey.schema_version,
    )
    if series_hit is None or (series_hit[2] and not swr_ok):
        return None
    docs = {
        'series_detail': {'payload': series_hit[0], 'revision': series_hit[1], 'stale': bool(series_hit[2])},
        'screen_related': {'payload': rel_hit[0], 'revision': rel_hit[1], 'stale': bool(rel_hit[2])},
    }
    if not episodes:
        rkey = series_release_index.key(media_id)
        rel_idx_hit = read_model_ram.get_push_fresh_document(
            db, rkey.namespace, rkey.identity, rkey.variant, rkey.schema_version,
        )
        if rel_idx_hit is None or (rel_idx_hit[2] and not swr_ok):
            return None
        docs['series_release'] = {'payload': rel_idx_hit[0], 'revision': rel_idx_hit[1], 'stale': bool(rel_idx_hit[2])}
    return docs


def _populate_title_docs_ram(db, media_id: int, title_docs: dict | None) -> None:
    """Populate RAM cache with public title read-model docs fetched in SQL."""
    from core import movie_read_model, read_model_ram, related_read_model, series_release_index

    if not title_docs or not read_model_ram.enabled():
        return
    mapping = {
        'movie_detail': movie_read_model.screen_key(media_id, MediaType.movie),
        'series_detail': movie_read_model.screen_key(media_id, MediaType.series),
        'screen_related': related_read_model.document_key(False, media_id),
        'series_release': series_release_index.key(media_id),
    }
    for ns, doc_key in mapping.items():
        entry = title_docs.get(ns)
        if isinstance(entry, dict) and entry.get('payload') is not None and entry.get('revision') is not None:
            read_model_ram.put_document(
                db, doc_key.namespace, doc_key.identity, doc_key.variant, doc_key.schema_version,
                payload=entry['payload'], revision=int(entry['revision']), stale=bool(entry.get('stale')),
            )


def _title_swr_enabled() -> bool:
    from core import read_model_ram

    return read_model_ram.enabled()


def _attach_title_detail_joins(query, media_id, viewer_id, *, episodes: bool, include_docs: bool = True):
    from core import movie_read_model, related_read_model, series_release_index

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
        observed = select(Collection.media_id).join(CollectionFile, CollectionFile.collection_id == Collection.id).where(
            Collection.user_id == viewer_id, Collection.media_id == Media.id,
            (CollectionFile.source.in_((CollectionSource.stremio, CollectionSource.nuvio)) |
             CollectionFile.library_member.is_(True)), CollectionFile.connection_id.is_not(None),
        ).correlate(Media).exists()
        desired = select(StreamingLibraryIntent.desired).where(
            StreamingLibraryIntent.user_id == viewer_id, StreamingLibraryIntent.media_id == Media.id,
        ).correlate(Media).scalar_subquery()
        query = query.add_columns(func.coalesce(desired, observed).label('library_desired'))
        names.append('library_desired')

    if not include_docs:
        return query, names

    clauses = []
    params = {}
    bind_specs = []
    if isinstance(media_id, int):
        params['title_doc_identity'] = str(media_id)
    else:
        bind_specs.append(bindparam('title_doc_identity', type_=String))
    sample_id = media_id if isinstance(media_id, int) else 0
    if not episodes:
        rkey = series_release_index.key(sample_id)
        clauses.append("(media.media_type = 'series' AND d.namespace = :sr_ns AND d.variant = :sr_var AND d.schema_version = :sr_ver)")
        params.update(sr_ns=rkey.namespace, sr_var=rkey.variant, sr_ver=rkey.schema_version)
    rel_key = related_read_model.document_key(False, sample_id)
    clauses.append("(d.namespace = :rel_ns AND d.variant = :rel_var AND d.schema_version = :rel_ver)")
    params.update(rel_ns=rel_key.namespace, rel_var=rel_key.variant, rel_ver=rel_key.schema_version)
    mkey = movie_read_model.screen_key(sample_id, MediaType.movie)
    clauses.append("(media.media_type = 'movie' AND d.namespace = :md_ns AND d.variant = :md_var AND d.schema_version = :md_ver)")
    params.update(md_ns=mkey.namespace, md_var=mkey.variant, md_ver=mkey.schema_version)
    skey = movie_read_model.screen_key(sample_id, MediaType.series)
    clauses.append("(media.media_type = 'series' AND d.namespace = :sd_ns AND d.variant = :sd_var AND d.schema_version = :sd_ver)")
    params.update(sd_ns=skey.namespace, sd_var=skey.variant, sd_ver=skey.schema_version)
    if clauses:
        stale_clause = "" if _title_swr_enabled() else "\n              AND NOT d.stale"
        docs_sub = sql_text(f"""
            SELECT jsonb_object_agg(d.namespace, jsonb_build_object('payload', d.payload, 'revision', d.revision, 'stale', d.stale)) AS docs
            FROM read_model_documents d
            WHERE media.id IS NOT NULL
              AND d.identity = :title_doc_identity
              AND NOT d.deleted{stale_clause}
              AND ({' OR '.join(clauses)})
        """).bindparams(*bind_specs, **params).columns(column('docs', JSONB)).scalar_subquery()
        query = query.add_columns(docs_sub.label('title_docs'))
        names.append('title_docs')
    return query, names


def attach_title_read(query, media_id, viewer_id, *, episodes: bool = False, include_docs: bool = True,
                      global_show_anime=None, global_tvdb_configured=None):
    """Attach a warm movie/series detail read onto an outer viewer-context query."""
    global_tvdb = (func.nullif(GlobalSettings.tvdb_api_key, '').is_not(None)
                   if global_tvdb_configured is None else literal(bool(global_tvdb_configured)))
    tvdb_configured = func.coalesce(
        or_(func.nullif(UserSettings.tvdb_api_key, '').is_not(None), global_tvdb),
        False,
    ).label('tvdb_configured')
    show_anime = (GlobalSettings.show_anime if global_show_anime is None
                  else literal(bool(global_show_anime))).label('show_anime')
    query = (
        query.outerjoin(Media, (Media.id == media_id) & Media.media_type.in_((MediaType.movie, MediaType.series)))
        .options(undefer(Media.screen_character_observation))
        .outerjoin(TrackedEntry, (TrackedEntry.media_id == Media.id) & (TrackedEntry.user_id == viewer_id))
        .outerjoin(MediaFavorite, (MediaFavorite.media_id == Media.id) & (MediaFavorite.user_id == viewer_id))
        .add_columns(Media, TrackedEntry, MediaFavorite.media_id.label('favorite_media_id'),
                     show_anime, tvdb_configured)
    )
    names = ['Media', 'TrackedEntry', 'favorite_media_id', 'show_anime', 'tvdb_configured']
    query, detail_names = _attach_title_detail_joins(
        query, media_id, viewer_id, episodes=episodes, include_docs=include_docs,
    )
    return query, [*names, *detail_names]


def unpack_attached_title(values, names):
    mapping = dict(zip(names, values))
    if mapping.get('Media') is None:
        return None
    return SimpleNamespace(**mapping)


async def read_title(
    db, media_id, viewer, background_tasks, episodes, *, profile_loaded=False,
    scores_configured: bool | None = None, prefetched=None,
    tvdb_configured: bool | None = None, has_streaming_library: bool | None = None,
    ram_docs: dict | None = None,
):
    await catalog_access(db, viewer)
    global_settings = await settings_store.get_global_settings(db)
    global_show_anime = bool(global_settings and global_settings.show_anime)
    global_tvdb_configured = bool(global_settings and global_settings.tvdb_api_key)
    if viewer is None and prefetched is None:
        from core import local_search_ram
        title_cache_key = local_search_ram.make_key(
            db, 'public_title_detail', int(media_id), bool(episodes), global_show_anime, global_tvdb_configured,
        )
        if title_cache_key is not None:
            cached_title = local_search_ram.get(title_cache_key)
            if cached_title is not None:
                return cached_title
            warm_flag = [False]

            async def _build_public_title():
                payload, is_warm = await _read_title_uncached(
                    db, media_id, None, background_tasks, episodes,
                    profile_loaded=profile_loaded, scores_configured=scores_configured,
                    prefetched=None, tvdb_configured=tvdb_configured,
                    has_streaming_library=has_streaming_library, ram_docs=ram_docs,
                    global_show_anime=global_show_anime,
                    global_tvdb_configured=global_tvdb_configured,
                )
                warm_flag[0] = is_warm
                return payload

            return await local_search_ram.get_or_build(
                title_cache_key,
                _build_public_title,
                is_empty_fn=lambda _: False,
                should_cache_fn=lambda _: warm_flag[0],
            )
    result, _ = await _read_title_uncached(
        db, media_id, viewer, background_tasks, episodes,
        profile_loaded=profile_loaded, scores_configured=scores_configured,
        prefetched=prefetched, tvdb_configured=tvdb_configured,
        has_streaming_library=has_streaming_library, ram_docs=ram_docs,
        global_show_anime=global_show_anime,
        global_tvdb_configured=global_tvdb_configured,
    )
    return result


async def _read_title_uncached(
    db, media_id, viewer, background_tasks, episodes, *, profile_loaded=False,
    scores_configured: bool | None = None, prefetched=None,
    tvdb_configured: bool | None = None, has_streaming_library: bool | None = None,
    ram_docs: dict | None = None, global_show_anime: bool = False,
    global_tvdb_configured: bool = False,
):
    from core import movie_read_model, related_read_model, series_read_model, series_release_index
    from core.read_models import Document
    from core.screen_character_art import character_readiness
    from models import GlobalSettings

    use_release_index = not episodes
    use_related = True
    if prefetched is not None:
        row = prefetched[0]
    else:
        if ram_docs is None:
            ram_docs = ram_cached_title_docs(db, media_id, episodes=episodes)
        query = (
            select(Media)
            .where(Media.id == media_id, Media.media_type.in_((MediaType.movie, MediaType.series)))
            .options(undefer(Media.screen_character_observation))
            .add_columns(
                (literal(global_show_anime) if global_show_anime is not None else
                 select(GlobalSettings.show_anime).where(GlobalSettings.id == 1).scalar_subquery()).label('show_anime'),
                or_(
                    select(UserSettings.id).where(
                        UserSettings.user_id == (viewer.id if viewer else -1),
                        func.nullif(UserSettings.tvdb_api_key, '').is_not(None),
                    ).exists(),
                    (literal(global_tvdb_configured) if global_tvdb_configured is not None else
                     select(GlobalSettings.id).where(
                         GlobalSettings.id == 1,
                         func.nullif(GlobalSettings.tvdb_api_key, '').is_not(None),
                     ).exists()),
                ).label('tvdb_configured'),
            )
        )
        if viewer:
            query = query.add_columns(TrackedEntry, MediaFavorite.media_id.label('favorite_media_id')).outerjoin(
                TrackedEntry, (TrackedEntry.media_id == Media.id) & (TrackedEntry.user_id == viewer.id)
            ).outerjoin(MediaFavorite, (MediaFavorite.media_id == Media.id) & (MediaFavorite.user_id == viewer.id))
            if not profile_loaded:
                query = query.add_columns(UserProfileData.minimum_movie_runtime, UserProfileData.excluded_categories).outerjoin(
                    UserProfileData, UserProfileData.user_id == viewer.id)
        query, _ = _attach_title_detail_joins(
            query, media_id, viewer.id if viewer else None, episodes=episodes, include_docs=ram_docs is None,
        )
        row = (await db.execute(query)).one_or_none()
    if row is None:
        raise HTTPException(404, "Title not found")
    media = row.Media
    if tvdb_configured is None:
        tvdb_configured = getattr(row, 'tvdb_configured', None)
    library_desired = getattr(row, 'library_desired', None)
    show_anime = bool(row.show_anime)
    if media_is_world_premiere(media) or (tracking_projection.is_anime(media) and not show_anime):
        raise HTTPException(404, "Title not found")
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
    from core.countries import screen_countries
    from core.media_credits import credit_delivery
    from core.media_details import screen_work, work_details
    from core.media_related import catalogue_related, deliver_screen_related, screen_related_candidates
    from core.screen_primary import screen_primary, snapshot_status
    from core.tracking_metadata import SeriesReleaseRows

    sql_title_docs = getattr(row, 'title_docs', None)
    if sql_title_docs is not None:
        _populate_title_docs_ram(db, media.id, sql_title_docs)
    raw_title_docs = sql_title_docs if sql_title_docs is not None else (ram_docs or {})
    swr_ok = _title_swr_enabled()
    title_docs = (
        raw_title_docs if swr_ok
        else {k: v for k, v in raw_title_docs.items() if not (isinstance(v, dict) and v.get('stale'))}
    )
    model = movie_read_model if media.media_type == MediaType.movie else series_read_model
    release_rows = SeriesReleaseRows(media) if model is series_read_model and not episodes else None
    if use_release_index and release_rows is not None and (media.tmdb_data or {}).get('tracking_catalogue_refreshed_at'):
        release_entry = title_docs.get('series_release')
        if release_entry is not None:
            release_rows = series_release_index.PreparedReleaseRows(media, release_entry['payload'])
            if release_entry.get('stale'):
                series_release_index.schedule(background_tasks, db.bind, media.id)
        else:
            series_release_index.schedule(background_tasks, db.bind, media.id)
    if model.read is not model._DEFAULT_READ:
        document = await model.read(db, media.id, lambda: catalog_access(db, viewer))
    else:
        doc_entry = title_docs.get('movie_detail' if model is movie_read_model else 'series_detail')
        document = (
            Document(doc_entry['payload'], doc_entry['revision'], bool(doc_entry.get('stale')))
            if doc_entry is not None else None
        )
    artwork = {}
    if document:
        credit_readiness = document.payload['credit_readiness']
        if model is series_read_model:
            details, primary, primary_status, artwork = await series_read_model.unpack(
                db, media, document, release_rows=release_rows,
            )
        else:
            details, primary, primary_status, artwork = movie_read_model.unpack(document)
    else:
        work = await screen_work(db, media)
        primary, primary_status = await screen_primary(db, media, work, release_rows=release_rows)
        # The signed-in page already loads People progressively. A local
        # title and its artwork can paint before that projection completes.
        include_people = not (model is movie_read_model and viewer and not episodes)
        details = await work_details(db, work, include_people=include_people, include_related=False)
        credit_readiness = await credit_delivery(db, media, work) if viewer and include_people else {}
    cutoff = credit_readiness.get('ready_until')
    details['credits_pending'] = bool(viewer and snapshot_status(datetime.fromisoformat(cutoff) if cutoff else None)['pending'])
    extension_cutoff = credit_readiness.get('extension_ready_until')
    details['credits_extension_pending'] = bool(
        viewer and credit_readiness.get('extension') and
        snapshot_status(datetime.fromisoformat(extension_cutoff) if extension_cutoff else None)['pending']
    )
    details['countries'] = details.get('countries') or screen_countries(media.tmdb_data or {})['countries']
    result_policy = result_filter_values(minimum_runtime, excluded_categories)
    related_entry = title_docs.get('screen_related') if use_related else None
    cards = related_entry['payload'] if related_entry is not None else None
    if cards is None:
        graph = await catalogue_related(db, details.get('catalogue_id'), media.media_type.value, all_candidates=True)
        cards = await screen_related_candidates(db, media, graph)
        if use_related:
            related_read_model.schedule(background_tasks, db.bind, media_id)
    elif use_related and related_entry.get('stale'):
        related_read_model.schedule(background_tasks, db.bind, media_id)
    details = await deliver_screen_related(db, media, details, cards, show_anime=show_anime, **result_policy)
    from core.media_images import screen_images

    details.update(screen_images(media, details))
    # Keep backdrop URLs and readiness from the same observation on the media row.
    details.update({field: artwork[field] for field in ('poster', 'artwork_preview') if field in artwork})
    preview_status = details.get('preview_status')
    if isinstance(preview_status, dict) and preview_status.get('state') == 'pending' and tvdb_configured is False:
        from core.config import settings as app_settings
        if not app_settings.tvdb_api_key:
            details['preview_status'] = {'state': 'unavailable'}
    details['character_status'] = character_readiness(media, details.get('catalogue_id'))
    from core.external_scores import effective_mdblist_key, scores_are_fresh

    scores_due = bool(viewer and media.tmdb_id and not scores_are_fresh(media))
    if scores_due and scores_configured is None:
        scores_configured = bool(await effective_mdblist_key(db, viewer.id))
    details['scores_pending'] = scores_due and bool(scores_configured)
    editor_entry = tracking_projection.entry_data(entry, media, True, favorite=favorite) if entry else None
    from core.tracking_editor import progress_context

    progress = await progress_context(db, media, editor_entry, release_rows=release_rows) if not episodes else {}
    if not document or document.stale:
        movie_read_model.schedule(background_tasks, db.bind, media.id, media.media_type)
    if viewer and model is series_read_model:
        from core.series_metadata_gaps import schedule
        schedule(background_tasks, db.bind, media, details)
    media_fields = tracking_projection.media_data(media)
    result = {
        **media_fields, **details, **primary, **progress,
        'tmdb_score': media_fields['tmdb_score'] or primary.get('tmdb_score'),
        'primary': primary, 'primary_status': primary_status, "favorite": favorite, "entry": editor_entry,
        "seasons": seasons, 'episodes_loaded': episodes, "friends": friends,
        "friends_average": sum(f["score"] for f in friends) / len(friends) if friends else None,
    }
    if has_streaming_library is not None and viewer is not None:
        result['editor_library'] = {'available': bool(has_streaming_library), 'desired': bool(library_desired)}
    return result, bool(document is not None and related_entry is not None)

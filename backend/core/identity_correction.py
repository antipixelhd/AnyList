"""High-confidence internal identity corrections with atomic audit records (3.1.6).

Only merges duplicate Media rows or relinks watch/tracking records when:
1. Both Media rows AND their dependent rows are row-locked in deterministic
   order and reloaded fresh from the database before validation,
2. Positive verified identity equivalence is established using valid, nonempty
   provider identifiers (never empty strings or mere absence of conflicts), and
3. Every dependent row and user-visible field (including ListItem notes/order
   and in-flight delivery jobs) is demonstrably equivalent and preserved without
   silent CASCADE data loss.
"""
import re
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update

from models.catalogue import CatalogueIdentity, CatalogueLegacyLink, MetadataSnapshot
from models.collection import Collection
from models.events import WatchEvent
from models.lists import ListItem
from models.media import Media
from models.media_translation import MediaTranslation
from models.playback_progress import PlaybackProgress
from models.playback_session import PlaybackSession
from models.plex_pending_push import PlexPendingPush
from models.ratings import Rating
from models.rewatch import RewatchProgress
from models.seasons import SeasonReconcileJob, SeriesSeason
from models.show import Show
from models.streaming_library import StreamingLibraryIntent
from models.tracking import (
    CloudAction,
    MediaFavorite,
    ProviderMatch,
    StreamAction,
    SyncReview,
    TrackedEntry,
    TrackingActivity,
    TrackingDeletion,
    TrackingDeliveryJob,
    TrackingSeasonReleaseObservation,
)
from models.watch_intent import WatchIntent

AUDIT_KIND = 'identity_relink_audit'
REVIEW_KIND = 'identity_relink_review'

_IMDB_TITLE_RE = re.compile(r'tt[0-9]{1,12}\Z')

_MEDIA_CATALOGUE_NAMESPACES = {
    'movie': frozenset({'tmdb.movie', 'tvdb.movie', 'imdb.title'}),
    'series': frozenset({'tmdb.series', 'tvdb.series', 'imdb.title'}),
}

_ENTRY_CONFLICT_FIELDS = (
    'status',
    'rating_mode',
    'manual_score',
    'season_scores',
    'progress',
    'season_cursor',
    'season_list_statuses',
    'latest_episode_activity',
    'manual_season_completions',
    'series_list_status',
    'notes',
    'start_date',
    'finish_date',
)

_ENTRY_BACKFILL_FIELDS = (
    'manual_score',
    'season_scores',
    'progress',
    'season_cursor',
    'season_list_statuses',
    'latest_episode_activity',
    'manual_season_completions',
    'series_list_status',
    'notes',
    'start_date',
    'start_date_source',
    'finish_date',
    'finish_date_source',
    'season_release_check_on',
    'status_source',
    'status_changed_at',
    'initial_import_completed_at',
)

# Tables whose rows require explicit manual review before a Media delete.
_REVIEW_ONLY_DEPENDENT_MODELS = (
    ('plex_pending_pushes', PlexPendingPush),
    ('tracking_deletions', TrackingDeletion),
    ('streaming_library_intents', StreamingLibraryIntent),
    ('series_seasons', SeriesSeason),
    ('season_reconcile_jobs', SeasonReconcileJob),
    ('playback_progress', PlaybackProgress),
    ('playback_sessions', PlaybackSession),
    ('watch_intents', WatchIntent),
    ('rewatch_progress', RewatchProgress),
    ('collections', Collection),
    ('tracking_season_release_observations', TrackingSeasonReleaseObservation),
    ('tracking_reviews', SyncReview),
    ('tracking_stream_actions', StreamAction),
    ('tracking_cloud_actions', CloudAction),
)


def _now_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _norm_text(value: str | None) -> str:
    return ' '.join((value or '').strip().casefold().split())


def _is_populated(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list)):
        return bool(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value != 0
    return True


def _valid_provider_id(field: str, value):
    """Return canonical non-empty provider ID or None for empty/malformed values."""
    if field in ('tmdb_id', 'tvdb_id'):
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        return None
    if field == 'imdb_id':
        if isinstance(value, str):
            cleaned = value.strip()
            if _IMDB_TITLE_RE.fullmatch(cleaned):
                return cleaned
        return None
    return None


def _provider_conflict(dup, canon) -> str | None:
    for field in ('tmdb_id', 'tvdb_id', 'imdb_id'):
        a = _valid_provider_id(field, getattr(dup, field, None))
        b = _valid_provider_id(field, getattr(canon, field, None))
        if a is not None and b is not None and a != b:
            return f'conflicting_{field}'
    return None


def _has_shared_provider_id(dup, canon) -> bool:
    for field in ('tmdb_id', 'tvdb_id', 'imdb_id'):
        a = _valid_provider_id(field, getattr(dup, field, None))
        b = _valid_provider_id(field, getattr(canon, field, None))
        if a is not None and b is not None and a == b:
            return True
    return False


async def _load_fresh_media(db, media_id: int) -> Media | None:
    return await db.scalar(
        select(Media).where(Media.id == media_id).execution_options(populate_existing=True)
    )


async def _load_fresh_show(db, show_id: int) -> Show | None:
    return await db.scalar(
        select(Show).where(Show.id == show_id).execution_options(populate_existing=True)
    )


async def _has_positive_equivalence(db, dup: Media, canon: Media, dup_link, canon_link) -> bool:
    """Require positive verified evidence that dup and canon denote the same work/episode."""
    if _has_shared_provider_id(dup, canon):
        return True
    if dup_link and canon_link and dup_link.entity_id == canon_link.entity_id:
        return True
    if dup.media_type.value == 'episode' and canon.media_type.value == 'episode':
        if (
            dup.season_number is not None
            and dup.episode_number is not None
            and dup.season_number == canon.season_number
            and dup.episode_number == canon.episode_number
        ):
            same_show = False
            if dup.show_id is not None and canon.show_id is not None:
                if dup.show_id == canon.show_id:
                    same_show = True
                else:
                    dup_show = await _load_fresh_show(db, dup.show_id)
                    canon_show = await _load_fresh_show(db, canon.show_id)
                    if dup_show and canon_show and not _provider_conflict(dup_show, canon_show):
                        same_show = _has_shared_provider_id(dup_show, canon_show)
            if same_show:
                if dup.release_date and canon.release_date and dup.release_date != canon.release_date:
                    return False
                if dup.title and canon.title and _norm_text(dup.title) != _norm_text(canon.title):
                    return False
                return True
    return False


async def _lock_pair_and_dependents(db, duplicate_media_id: int, canonical_media_id: int) -> None:
    """Lock both Media rows and their mutable dependent rows in deterministic order."""
    pair = sorted({duplicate_media_id, canonical_media_id})
    await db.execute(
        select(Media.id)
        .where(Media.id.in_(pair))
        .order_by(Media.id.asc())
        .with_for_update()
    )
    for model, order_col in (
        (TrackedEntry, TrackedEntry.id),
        (Rating, Rating.id),
        (ListItem, ListItem.id),
        (TrackingDeliveryJob, TrackingDeliveryJob.id),
        (ProviderMatch, ProviderMatch.id),
        (WatchEvent, WatchEvent.id),
    ):
        await db.execute(
            select(order_col)
            .where(model.media_id.in_(pair))
            .order_by(order_col.asc())
            .with_for_update()
        )
    await db.execute(
        select(MediaFavorite.user_id, MediaFavorite.media_id)
        .where(MediaFavorite.media_id.in_(pair))
        .order_by(MediaFavorite.media_id.asc(), MediaFavorite.user_id.asc())
        .with_for_update()
    )
    await db.execute(
        select(CatalogueLegacyLink.media_id)
        .where(CatalogueLegacyLink.media_id.in_(pair))
        .order_by(CatalogueLegacyLink.media_id.asc())
        .with_for_update()
    )


async def evaluate_relink(db, duplicate_media_id: int, canonical_media_id: int) -> dict:
    """Verify whether relinking duplicate_media_id -> canonical_media_id is UX-equivalent."""
    reasons = []
    if duplicate_media_id == canonical_media_id:
        return {'safe': False, 'reasons': ['same_media_id'], 'summary': {}}

    dup = await _load_fresh_media(db, duplicate_media_id)
    canon = await _load_fresh_media(db, canonical_media_id)
    if not dup or not canon:
        return {'safe': False, 'reasons': ['missing_media'], 'summary': {}}
    if dup.media_type != canon.media_type:
        reasons.append('media_type_mismatch')

    if conflict := _provider_conflict(dup, canon):
        reasons.append(conflict)

    # Episode-level equivalence: same displayed order and compatible parent show.
    if dup.media_type.value == 'episode' and canon.media_type.value == 'episode':
        if dup.season_number != canon.season_number or dup.episode_number != canon.episode_number:
            reasons.append('episode_order_mismatch')
        if dup.show_id and canon.show_id and dup.show_id != canon.show_id:
            dup_show = await _load_fresh_show(db, dup.show_id)
            canon_show = await _load_fresh_show(db, canon.show_id)
            if dup_show and canon_show and _provider_conflict(dup_show, canon_show):
                reasons.append('split_series_conflict')

    # Catalogue root conflict check (protects distinct split-series entities).
    dup_link = await db.scalar(
        select(CatalogueLegacyLink)
        .where(CatalogueLegacyLink.media_id == duplicate_media_id)
        .execution_options(populate_existing=True)
    )
    canon_link = await db.scalar(
        select(CatalogueLegacyLink)
        .where(CatalogueLegacyLink.media_id == canonical_media_id)
        .execution_options(populate_existing=True)
    )
    if dup_link and canon_link and dup_link.entity_id != canon_link.entity_id:
        reasons.append('conflicting_catalogue_link')
        dup_ids = dict(
            (
                await db.execute(
                    select(CatalogueIdentity.namespace, CatalogueIdentity.external_id).where(
                        CatalogueIdentity.entity_id == dup_link.entity_id
                    )
                )
            ).all()
        )
        canon_ids = dict(
            (
                await db.execute(
                    select(CatalogueIdentity.namespace, CatalogueIdentity.external_id).where(
                        CatalogueIdentity.entity_id == canon_link.entity_id
                    )
                )
            ).all()
        )
        for ns in set(dup_ids) & set(canon_ids):
            if dup_ids[ns] != canon_ids[ns]:
                reasons.append(f'split_entity_conflict:{ns}')

    # Validate any CatalogueLegacyLink that will remain on canonical (including transferred dup_link)
    # against BOTH surviving Media's provider IDs and backfilled dup provider IDs.
    effective_link = canon_link or dup_link
    if effective_link is not None:
        from models.catalogue import CatalogueEntity as _CE
        linked_ent = await db.scalar(
            select(_CE).where(_CE.id == effective_link.entity_id).execution_options(populate_existing=True)
        )
        if linked_ent is None:
            reasons.append('missing_catalogue_entity')
        else:
            if dup.media_type.value in ('movie', 'series') and linked_ent.kind != dup.media_type.value:
                reasons.append('conflicting_catalogue_kind')
            linked_ids = (
                await db.execute(
                    select(CatalogueIdentity.namespace, CatalogueIdentity.external_id).where(
                        CatalogueIdentity.entity_id == linked_ent.id
                    )
                )
            ).all()
            allowed_namespaces = _MEDIA_CATALOGUE_NAMESPACES.get(dup.media_type.value)
            if allowed_namespaces is not None:
                for ns, _ext_id in linked_ids:
                    if ns not in allowed_namespaces:
                        reasons.append(f'conflicting_catalogue_namespace:{ns}')
            expected_ns = {
                f'tmdb.{dup.media_type.value}': (
                    _valid_provider_id('tmdb_id', canon.tmdb_id) or _valid_provider_id('tmdb_id', dup.tmdb_id)
                ),
                f'tvdb.{dup.media_type.value}': (
                    _valid_provider_id('tvdb_id', canon.tvdb_id) or _valid_provider_id('tvdb_id', dup.tvdb_id)
                ),
                'imdb.title': (
                    _valid_provider_id('imdb_id', canon.imdb_id) or _valid_provider_id('imdb_id', dup.imdb_id)
                ),
            }
            for ns, ext_id in linked_ids:
                if ns in expected_ns and expected_ns[ns] is not None:
                    if str(ext_id).strip() != str(expected_ns[ns]):
                        reasons.append(f'conflicting_transferred_catalogue_identity:{ns}')

    # Positive verified identity equivalence is mandatory.
    if not reasons and not await _has_positive_equivalence(db, dup, canon, dup_link, canon_link):
        reasons.append('unverified_identity_equivalence')

    # Per-user TrackedEntry history equivalence across ALL user-visible fields (fresh reads).
    dup_entries = {
        row.user_id: row
        for row in (
            await db.scalars(
                select(TrackedEntry)
                .where(TrackedEntry.media_id == duplicate_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    canon_entries = {
        row.user_id: row
        for row in (
            await db.scalars(
                select(TrackedEntry)
                .where(TrackedEntry.media_id == canonical_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    for uid in set(dup_entries) & set(canon_entries):
        d_ent, c_ent = dup_entries[uid], canon_entries[uid]
        for field in _ENTRY_CONFLICT_FIELDS:
            d_val = getattr(d_ent, field)
            c_val = getattr(c_ent, field)
            if field in ('status', 'rating_mode'):
                if d_val != c_val:
                    reasons.append(f'conflicting_user_history:{field}')
            elif _is_populated(d_val) and _is_populated(c_val):
                left = d_val.strip() if isinstance(d_val, str) else d_val
                right = c_val.strip() if isinstance(c_val, str) else c_val
                if left != right:
                    reasons.append(f'conflicting_user_history:{field}')
        if (
            d_ent.status_source
            and c_ent.status_source
            and d_ent.status_source != c_ent.status_source
            and d_ent.status_changed_at != c_ent.status_changed_at
        ):
            reasons.append('conflicting_user_history:status_provenance')

    # Per-user Rating equivalence on full unique scope (user_id, season_number, episode_order).
    rating_key = lambda r: (r.user_id, r.season_number, r.episode_order)
    dup_ratings = {
        rating_key(row): row
        for row in (
            await db.scalars(
                select(Rating)
                .where(Rating.media_id == duplicate_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    canon_ratings = {
        rating_key(row): row
        for row in (
            await db.scalars(
                select(Rating)
                .where(Rating.media_id == canonical_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    for key in set(dup_ratings) & set(canon_ratings):
        d_rat, c_rat = dup_ratings[key], canon_ratings[key]
        if d_rat.rating != c_rat.rating or (d_rat.review and c_rat.review and d_rat.review.strip() != c_rat.review.strip()):
            reasons.append('conflicting_user_ratings')

    # ListItem collision equivalence: check notes and displayed sort_order in same list.
    list_key = lambda item: (item.list_id, item.season_number)
    dup_list_items = {
        list_key(row): row
        for row in (
            await db.scalars(
                select(ListItem)
                .where(ListItem.media_id == duplicate_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    canon_list_items = {
        list_key(row): row
        for row in (
            await db.scalars(
                select(ListItem)
                .where(ListItem.media_id == canonical_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    for key in set(dup_list_items) & set(canon_list_items):
        d_item, c_item = dup_list_items[key], canon_list_items[key]
        if d_item.notes and c_item.notes and d_item.notes.strip() != c_item.notes.strip():
            reasons.append('conflicting_list_item:notes')
        if d_item.sort_order != c_item.sort_order:
            reasons.append('conflicting_list_item:sort_order')

    # Active in-flight sync delivery jobs must not be mutated mid-dispatch.
    dispatching_jobs = await db.scalar(
        select(func.count()).select_from(TrackingDeliveryJob).where(
            TrackingDeliveryJob.media_id.in_((duplicate_media_id, canonical_media_id)),
            TrackingDeliveryJob.state == 'dispatching',
        )
    )
    if dispatching_jobs:
        reasons.append('active_sync_job_dispatching')

    # Never allow ON DELETE CASCADE to silently drop rows from unmerged dependent tables.
    for table_name, model in _REVIEW_ONLY_DEPENDENT_MODELS:
        count = await db.scalar(
            select(func.count()).select_from(model).where(model.media_id == duplicate_media_id)
        )
        if count:
            reasons.append(f'dependent_rows_require_review:{table_name}')

    watch_count = await db.scalar(
        select(func.count()).select_from(WatchEvent).where(WatchEvent.media_id == duplicate_media_id)
    )
    fav_count = await db.scalar(
        select(func.count()).select_from(MediaFavorite).where(MediaFavorite.media_id == duplicate_media_id)
    )
    delivery_job_count = await db.scalar(
        select(func.count()).select_from(TrackingDeliveryJob).where(TrackingDeliveryJob.media_id == duplicate_media_id)
    )
    provider_match_count = await db.scalar(
        select(func.count()).select_from(ProviderMatch).where(ProviderMatch.media_id == duplicate_media_id)
    )

    unique_reasons = sorted(set(reasons))
    return {
        'safe': not unique_reasons,
        'reasons': unique_reasons,
        'summary': {
            'duplicate_media_id': duplicate_media_id,
            'canonical_media_id': canonical_media_id,
            'media_type': dup.media_type.value,
            'watch_events': watch_count or 0,
            'tracked_entries': len(dup_entries),
            'ratings': len(dup_ratings),
            'list_items': len(dup_list_items),
            'favorites': fav_count or 0,
            'delivery_jobs': delivery_job_count or 0,
            'provider_matches': provider_match_count or 0,
        },
    }


async def _record_snapshot(db, kind: str, key: str, entity_id: int | None, payload: dict, coverage: dict):
    existing = await db.scalar(
        select(MetadataSnapshot).where(
            MetadataSnapshot.provider == 'internal',
            MetadataSnapshot.kind == kind,
            MetadataSnapshot.external_id == key,
        )
    )
    stamp = _now_naive()
    if existing:
        existing.entity_id = entity_id
        existing.payload = payload
        existing.coverage = coverage
        existing.fetched_at = stamp
    else:
        db.add(
            MetadataSnapshot(
                provider='internal',
                kind=kind,
                external_id=key,
                entity_id=entity_id,
                payload=payload,
                coverage=coverage,
                fetched_at=stamp,
            )
        )


async def apply_relink(
    db,
    duplicate_media_id: int,
    canonical_media_id: int,
    *,
    reason: str = 'duplicate_identity',
    evidence: dict | None = None,
) -> dict:
    """Atomically lock Media + dependents, validate fresh state, and relink or record review hold."""
    if duplicate_media_id != canonical_media_id:
        await _lock_pair_and_dependents(db, duplicate_media_id, canonical_media_id)

    check = await evaluate_relink(db, duplicate_media_id, canonical_media_id)
    audit_key = f'{duplicate_media_id}->{canonical_media_id}'
    canon_link = await db.scalar(
        select(CatalogueLegacyLink)
        .where(CatalogueLegacyLink.media_id == canonical_media_id)
        .execution_options(populate_existing=True)
    )
    canon_entity_id = canon_link.entity_id if canon_link else None

    if not check['safe']:
        await _record_snapshot(
            db,
            REVIEW_KIND,
            audit_key,
            canon_entity_id,
            {
                'duplicate_media_id': duplicate_media_id,
                'canonical_media_id': canonical_media_id,
                'reason': reason,
                'refusal_reasons': check['reasons'],
                'summary': check['summary'],
                'evidence': evidence or {},
            },
            {'applied': False, 'review_required': True},
        )
        await db.flush()
        return {
            'applied': False,
            'review_required': True,
            'reasons': check['reasons'],
            'audit_key': audit_key,
        }

    dup = await _load_fresh_media(db, duplicate_media_id)
    canon = await _load_fresh_media(db, canonical_media_id)

    # Backfill missing valid provider IDs on canonical without overwriting existing valid ones.
    for field in ('tmdb_id', 'tvdb_id', 'imdb_id'):
        if _valid_provider_id(field, getattr(canon, field, None)) is None:
            valid_dup = _valid_provider_id(field, getattr(dup, field, None))
            if valid_dup is not None:
                setattr(canon, field, valid_dup)

    # 1. Relink WatchEvent rows preserving every watch timestamp & repeat watch.
    watch_res = await db.execute(
        update(WatchEvent).where(WatchEvent.media_id == duplicate_media_id).values(media_id=canonical_media_id)
    )

    # 2. Relink or merge non-conflicting TrackedEntry rows preserving EVERY populated field.
    dup_entries = (
        await db.scalars(
            select(TrackedEntry)
            .where(TrackedEntry.media_id == duplicate_media_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    canon_by_user = {
        row.user_id: row
        for row in (
            await db.scalars(
                select(TrackedEntry)
                .where(TrackedEntry.media_id == canonical_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    relinked_entries = 0
    for d_ent in dup_entries:
        c_ent = canon_by_user.get(d_ent.user_id)
        if c_ent is None:
            d_ent.media_id = canonical_media_id
            relinked_entries += 1
        else:
            for field in _ENTRY_BACKFILL_FIELDS:
                d_val = getattr(d_ent, field)
                c_val = getattr(c_ent, field)
                if not _is_populated(c_val) and _is_populated(d_val):
                    setattr(c_ent, field, d_val)
            if d_ent.favorite:
                c_ent.favorite = True
            c_ent.rewatch_count = max(c_ent.rewatch_count or 0, d_ent.rewatch_count or 0)
            await db.delete(d_ent)
            relinked_entries += 1

    # 3. Relink Rating rows on full (user_id, season_number, episode_order) key.
    rating_key = lambda r: (r.user_id, r.season_number, r.episode_order)
    dup_ratings = (
        await db.scalars(
            select(Rating)
            .where(Rating.media_id == duplicate_media_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    canon_ratings_map = {
        rating_key(row): row
        for row in (
            await db.scalars(
                select(Rating)
                .where(Rating.media_id == canonical_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    for d_rat in dup_ratings:
        c_rat = canon_ratings_map.get(rating_key(d_rat))
        if c_rat is not None:
            if not c_rat.review and d_rat.review:
                c_rat.review = d_rat.review
            await db.delete(d_rat)
        else:
            d_rat.media_id = canonical_media_id

    # 4. Relink ListItem rows, preserving notes when merging identical (list_id, season_number).
    list_key = lambda item: (item.list_id, item.season_number)
    dup_items = (
        await db.scalars(
            select(ListItem)
            .where(ListItem.media_id == duplicate_media_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    canon_items_map = {
        list_key(row): row
        for row in (
            await db.scalars(
                select(ListItem)
                .where(ListItem.media_id == canonical_media_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    for item in dup_items:
        c_item = canon_items_map.get(list_key(item))
        if c_item is not None:
            if not _is_populated(c_item.notes) and _is_populated(item.notes):
                c_item.notes = item.notes
            await db.delete(item)
        else:
            item.media_id = canonical_media_id

    # 5. Relink MediaFavorite rows.
    dup_favs = (
        await db.scalars(
            select(MediaFavorite)
            .where(MediaFavorite.media_id == duplicate_media_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    canon_fav_users = set(
        (await db.scalars(select(MediaFavorite.user_id).where(MediaFavorite.media_id == canonical_media_id))).all()
    )
    for fav in dup_favs:
        if fav.user_id in canon_fav_users:
            await db.delete(fav)
        else:
            fav.media_id = canonical_media_id

    # 6. Relink TrackingActivity, non-dispatching TrackingDeliveryJob, ProviderMatch, MediaTranslation.
    await db.execute(
        update(TrackingActivity)
        .where(TrackingActivity.media_id == duplicate_media_id)
        .values(media_id=canonical_media_id)
    )
    jobs_res = await db.execute(
        update(TrackingDeliveryJob)
        .where(
            TrackingDeliveryJob.media_id == duplicate_media_id,
            TrackingDeliveryJob.state != 'dispatching',
        )
        .values(media_id=canonical_media_id)
    )
    matches_res = await db.execute(
        update(ProviderMatch)
        .where(ProviderMatch.media_id == duplicate_media_id)
        .values(media_id=canonical_media_id)
    )
    dup_translations = (
        await db.scalars(select(MediaTranslation).where(MediaTranslation.media_id == duplicate_media_id))
    ).all()
    canon_langs = set(
        (await db.scalars(select(MediaTranslation.language).where(MediaTranslation.media_id == canonical_media_id))).all()
    )
    for tr in dup_translations:
        if tr.language in canon_langs:
            await db.delete(tr)
        else:
            tr.media_id = canonical_media_id

    # 7. Preserve CatalogueLegacyLink (transfer if only duplicate had one) and delete duplicate Media.
    dup_link = await db.scalar(
        select(CatalogueLegacyLink)
        .where(CatalogueLegacyLink.media_id == duplicate_media_id)
        .execution_options(populate_existing=True)
    )
    if dup_link is not None and canon_link is None:
        await db.execute(
            update(CatalogueLegacyLink)
            .where(CatalogueLegacyLink.media_id == duplicate_media_id)
            .values(media_id=canonical_media_id)
        )
        canon_entity_id = dup_link.entity_id
    elif dup_link is not None:
        await db.execute(delete(CatalogueLegacyLink).where(CatalogueLegacyLink.media_id == duplicate_media_id))
    await db.flush()
    await db.delete(dup)

    # 8. Durable atomic audit record.
    audit_payload = {
        'duplicate_media_id': duplicate_media_id,
        'canonical_media_id': canonical_media_id,
        'reason': reason,
        'relinked_watches': watch_res.rowcount or 0,
        'relinked_entries': relinked_entries,
        'relinked_delivery_jobs': jobs_res.rowcount or 0,
        'relinked_provider_matches': matches_res.rowcount or 0,
        'summary': check['summary'],
        'evidence': evidence or {},
    }
    await _record_snapshot(
        db,
        AUDIT_KIND,
        audit_key,
        canon_entity_id,
        audit_payload,
        {'applied': True, 'review_required': False},
    )
    await db.flush()
    return {
        'applied': True,
        'review_required': False,
        'canonical_media_id': canonical_media_id,
        'relinked_watches': watch_res.rowcount or 0,
        'relinked_entries': relinked_entries,
        'relinked_delivery_jobs': jobs_res.rowcount or 0,
        'relinked_provider_matches': matches_res.rowcount or 0,
        'audit_key': audit_key,
    }

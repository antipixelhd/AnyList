"""High-confidence internal identity corrections with atomic audit records (3.1.6).

Only merges duplicate Media rows or relinks watch/tracking records when the
resulting user experience is demonstrably equivalent. Conflicting provider
identities, split series, ambiguous mappings, or conflicting user histories
are refused and recorded for review without mutating user data.
"""
from datetime import datetime, timezone

from sqlalchemy import delete, select, update

from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueLegacyLink, MetadataSnapshot
from models.events import WatchEvent
from models.lists import ListItem
from models.media import Media
from models.ratings import Rating
from models.show import Show
from models.tracking import MediaFavorite, TrackedEntry, TrackingActivity

AUDIT_KIND = 'identity_relink_audit'
REVIEW_KIND = 'identity_relink_review'


def _now_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _provider_conflict(dup, canon):
    for field in ('tmdb_id', 'tvdb_id', 'imdb_id'):
        a = getattr(dup, field, None)
        b = getattr(canon, field, None)
        if a is not None and b is not None and a != b:
            return f'conflicting_{field}'
    return None


async def evaluate_relink(db, duplicate_media_id: int, canonical_media_id: int) -> dict:
    """Verify whether relinking duplicate_media_id -> canonical_media_id is UX-equivalent."""
    reasons = []
    if duplicate_media_id == canonical_media_id:
        return {'safe': False, 'reasons': ['same_media_id'], 'summary': {}}

    dup = await db.get(Media, duplicate_media_id)
    canon = await db.get(Media, canonical_media_id)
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
            dup_show = await db.get(Show, dup.show_id)
            canon_show = await db.get(Show, canon.show_id)
            if dup_show and canon_show and _provider_conflict(dup_show, canon_show):
                reasons.append('split_series_conflict')

    # Catalogue root conflict check (protects distinct split-series entities).
    dup_link = await db.get(CatalogueLegacyLink, duplicate_media_id)
    canon_link = await db.get(CatalogueLegacyLink, canonical_media_id)
    if dup_link and canon_link and dup_link.entity_id != canon_link.entity_id:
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

    # Per-user TrackedEntry history equivalence.
    dup_entries = {
        row.user_id: row
        for row in (await db.scalars(select(TrackedEntry).where(TrackedEntry.media_id == duplicate_media_id))).all()
    }
    canon_entries = {
        row.user_id: row
        for row in (await db.scalars(select(TrackedEntry).where(TrackedEntry.media_id == canonical_media_id))).all()
    }
    for uid in set(dup_entries) & set(canon_entries):
        d_ent, c_ent = dup_entries[uid], canon_entries[uid]
        if d_ent.status != c_ent.status:
            reasons.append('conflicting_user_history:status')
        if d_ent.manual_score is not None and c_ent.manual_score is not None and d_ent.manual_score != c_ent.manual_score:
            reasons.append('conflicting_user_history:manual_score')
        if d_ent.progress and c_ent.progress and d_ent.progress != c_ent.progress:
            reasons.append('conflicting_user_history:progress')
        if d_ent.notes and c_ent.notes and d_ent.notes.strip() != c_ent.notes.strip():
            reasons.append('conflicting_user_history:notes')

    # Per-user Rating equivalence.
    dup_ratings = {
        row.user_id: row
        for row in (await db.scalars(select(Rating).where(Rating.media_id == duplicate_media_id))).all()
    }
    canon_ratings = {
        row.user_id: row
        for row in (await db.scalars(select(Rating).where(Rating.media_id == canonical_media_id))).all()
    }
    for uid in set(dup_ratings) & set(canon_ratings):
        if dup_ratings[uid].rating != canon_ratings[uid].rating:
            reasons.append('conflicting_user_ratings')

    watch_count = len(
        (await db.scalars(select(WatchEvent.id).where(WatchEvent.media_id == duplicate_media_id))).all()
    )
    list_count = len(
        (await db.scalars(select(ListItem.id).where(ListItem.media_id == duplicate_media_id))).all()
    )
    fav_count = len(
        (await db.scalars(select(MediaFavorite.user_id).where(MediaFavorite.media_id == duplicate_media_id))).all()
    )

    unique_reasons = sorted(set(reasons))
    return {
        'safe': not unique_reasons,
        'reasons': unique_reasons,
        'summary': {
            'duplicate_media_id': duplicate_media_id,
            'canonical_media_id': canonical_media_id,
            'media_type': dup.media_type.value,
            'watch_events': watch_count,
            'tracked_entries': len(dup_entries),
            'ratings': len(dup_ratings),
            'list_items': list_count,
            'favorites': fav_count,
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
    """Atomically relink a verified duplicate Media row or record a review hold."""
    check = await evaluate_relink(db, duplicate_media_id, canonical_media_id)
    audit_key = f'{duplicate_media_id}->{canonical_media_id}'
    canon_link = await db.get(CatalogueLegacyLink, canonical_media_id)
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

    dup = await db.get(Media, duplicate_media_id)
    canon = await db.get(Media, canonical_media_id)

    # Backfill missing provider IDs on canonical without overwriting existing ones.
    for field in ('tmdb_id', 'tvdb_id', 'imdb_id'):
        if getattr(canon, field, None) is None and getattr(dup, field, None) is not None:
            setattr(canon, field, getattr(dup, field))

    # 1. Relink WatchEvent rows preserving every watch timestamp & repeat watch.
    watch_res = await db.execute(
        update(WatchEvent).where(WatchEvent.media_id == duplicate_media_id).values(media_id=canonical_media_id)
    )

    # 2. Relink or merge non-conflicting TrackedEntry rows.
    dup_entries = (await db.scalars(select(TrackedEntry).where(TrackedEntry.media_id == duplicate_media_id))).all()
    canon_by_user = {
        row.user_id: row
        for row in (await db.scalars(select(TrackedEntry).where(TrackedEntry.media_id == canonical_media_id))).all()
    }
    relinked_entries = 0
    for d_ent in dup_entries:
        c_ent = canon_by_user.get(d_ent.user_id)
        if c_ent is None:
            d_ent.media_id = canonical_media_id
            relinked_entries += 1
        else:
            if c_ent.manual_score is None and d_ent.manual_score is not None:
                c_ent.manual_score = d_ent.manual_score
            if not c_ent.progress and d_ent.progress:
                c_ent.progress = d_ent.progress
            if not c_ent.notes and d_ent.notes:
                c_ent.notes = d_ent.notes
            if d_ent.favorite:
                c_ent.favorite = True
            c_ent.rewatch_count = max(c_ent.rewatch_count or 0, d_ent.rewatch_count or 0)
            await db.delete(d_ent)
            relinked_entries += 1

    # 3. Relink Rating rows (deduping identical user ratings).
    dup_ratings = (await db.scalars(select(Rating).where(Rating.media_id == duplicate_media_id))).all()
    canon_rating_users = set(
        (await db.scalars(select(Rating.user_id).where(Rating.media_id == canonical_media_id))).all()
    )
    for d_rat in dup_ratings:
        if d_rat.user_id in canon_rating_users:
            await db.delete(d_rat)
        else:
            d_rat.media_id = canonical_media_id

    # 4. Relink ListItem rows (preserving order; skipping only if already in same list).
    dup_items = (await db.scalars(select(ListItem).where(ListItem.media_id == duplicate_media_id))).all()
    canon_lists = set(
        (await db.scalars(select(ListItem.list_id).where(ListItem.media_id == canonical_media_id))).all()
    )
    for item in dup_items:
        if item.list_id in canon_lists:
            await db.delete(item)
        else:
            item.media_id = canonical_media_id

    # 5. Relink MediaFavorite rows.
    dup_favs = (await db.scalars(select(MediaFavorite).where(MediaFavorite.media_id == duplicate_media_id))).all()
    canon_fav_users = set(
        (await db.scalars(select(MediaFavorite.user_id).where(MediaFavorite.media_id == canonical_media_id))).all()
    )
    for fav in dup_favs:
        if fav.user_id in canon_fav_users:
            await db.delete(fav)
        else:
            fav.media_id = canonical_media_id

    # 6. Relink TrackingActivity rows.
    await db.execute(
        update(TrackingActivity)
        .where(TrackingActivity.media_id == duplicate_media_id)
        .values(media_id=canonical_media_id)
    )

    # 7. Clean duplicate legacy link and duplicate Media row.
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
        'audit_key': audit_key,
    }

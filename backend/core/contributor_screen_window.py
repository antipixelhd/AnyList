"""Screen credit window selection and private card output for the current viewer."""

from datetime import date
from types import SimpleNamespace

from sqlalchemy import Integer, String, and_, bindparam, column, func, or_, select, true
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from core.tracking_editor import apply_editor_context, attach_contributor_editor_context, editor_window
from models import Media
from models.tracking import TrackedEntry


def _overlay_maps(overlay: dict):
    by_id = {}
    by_external = {}
    available = bool(overlay.get('available'))
    for item in overlay.get('rows') or ():
        cached = SimpleNamespace(
            id=item['id'],
            media_type=item['media_type'],
            tmdb_id=item['tmdb_id'],
            imdb_id=item['imdb_id'],
            release_date=item['release_date'],
            poster_path=item['poster_path'],
            backdrop_path=item['backdrop_path'],
            tmdb_data=item.get('tmdb_data') or {},
        )
        raw_entry = item.get('entry')
        entry = None
        if raw_entry is not None:
            start = raw_entry.get('start_date')
            finish = raw_entry.get('finish_date')
            entry = SimpleNamespace(
                status=raw_entry['status'],
                progress=raw_entry['progress'],
                manual_score=raw_entry['manual_score'],
                rating_mode=raw_entry['rating_mode'],
                season_scores=raw_entry['season_scores'],
                favorite=raw_entry['favorite'],
                start_date=date.fromisoformat(start) if isinstance(start, str) else start,
                finish_date=date.fromisoformat(finish) if isinstance(finish, str) else finish,
                rewatch_count=raw_entry['rewatch_count'],
                notes=raw_entry['notes'],
            )
        record = (cached, entry, bool(item.get('favorite')), bool(item.get('desired')))
        by_id[cached.id] = record
        if cached.tmdb_id is not None:
            # Prefer highest media.id on external tie, matching membership_rows ORDER BY id DESC.
            ext_key = (cached.media_type, cached.tmdb_id)
            prev = by_external.get(ext_key)
            if prev is None or cached.id > prev[0].id:
                by_external[ext_key] = record
    return by_id, by_external, available


def _match_work(work, by_id, by_external, *, local_only: bool):
    matched = by_id.get(work.get('id'))
    if matched is None and not local_only:
        matched = by_external.get((work['type'], work.get('tmdb_id')))
    return matched


def apply_timeline_overlay(overlay: dict, known, visible, *, local_only: bool = False) -> int:
    """Apply prefetched viewer overlay for Studio timelines with zero SQL queries."""
    by_id, by_external, available = _overlay_maps(overlay)
    list_count = 0
    for work in known:
        matched = _match_work(work, by_id, by_external, local_only=local_only)
        if matched and matched[1] is not None and matched[1].status:
            list_count += 1
    for work in visible:
        matched = _match_work(work, by_id, by_external, local_only=local_only)
        cached, entry, favorite, desired = matched or (None, None, False, False)
        apply_editor_context(work, cached, entry, favorite, available=available, desired=desired, include_background=False)
    return list_count


def apply_window_overlay(overlay: dict, works, *, media_type, list_scope, status, page, page_size, local_only: bool = False):
    """Apply prefetched viewer overlay for Person/Studio credit windows with zero SQL queries."""
    if not works:
        return [], 0, 0, False, False
    by_id, by_external, available = _overlay_maps(overlay)
    list_count = 0
    eligible = []
    for work in works:
        matched = _match_work(work, by_id, by_external, local_only=local_only)
        entry_status = matched[1].status if (matched and matched[1] is not None and matched[1].status) else None
        if entry_status is not None:
            list_count += 1
        if media_type != 'all' and work['type'] != media_type:
            continue
        if list_scope != 'all' and (entry_status is not None) != (list_scope == 'in'):
            continue
        if status and entry_status != status:
            continue
        eligible.append((work, matched))
    total = len(eligible)
    has_series = any(w['type'] == 'series' and w.get('tmdb_id') is not None for w, _ in eligible)
    start = (page - 1) * page_size
    selected = []
    for work, matched in eligible[start:start + page_size]:
        cached, entry, favorite, desired = matched or (None, None, False, False)
        apply_editor_context(work, cached, entry, favorite, available=available, desired=desired, include_background=False)
        selected.append(work)
    return selected, list_count, total, start + page_size < total, has_series


def membership_rows(viewer_id, works, *, local_only=False):
    inputs = [{'ordinal': i, 'media_id': work.get('id'), 'tmdb_id': work.get('tmdb_id'), 'kind': work['type']}
              for i, work in enumerate(works) if not local_only or work.get('id')]
    source = func.jsonb_to_recordset(bindparam('works', type_=JSONB)).table_valued(
        column('ordinal', Integer), column('media_id', Integer), column('tmdb_id', Integer),
        column('kind', String)).render_derived(name='screen_career_works', with_types=True)
    media_id, rows = source.c.media_id, source
    if not local_only:
        match = select(Media.id).where(or_(Media.id == source.c.media_id,
            and_(Media.tmdb_id == source.c.tmdb_id, Media.media_type.cast(String) == source.c.kind))
        ).order_by((Media.id == source.c.media_id).desc().nulls_last(), Media.id.desc()).limit(1).lateral()
        media_id, rows = match.c.id, source.outerjoin(match, true())
    matched = select(source.c.ordinal, source.c.kind, source.c.tmdb_id, media_id.label('media_id'),
        func.nullif(TrackedEntry.status, '').label('status')).select_from(rows.outerjoin(TrackedEntry,
        and_(TrackedEntry.media_id == media_id, TrackedEntry.user_id == viewer_id))).cte('screen_works_membership')
    return matched, {'works': inputs}


async def read_timeline_editor(db, viewer, known, visible, *, local_only=False):
    """Keep the saved career's exact list count while enriching the merged visible page."""
    if not known:
        await attach_contributor_editor_context(db, viewer, visible)
        return 0
    if local_only:
        # The validated career rules out local aliases for works without an ID.
        # Keep duplicate IDs in the count, since the total counts works in the career.
        bindings = {'career_media_ids': [work['id'] for work in known if work.get('id')]}
        media_id = func.unnest(bindparam('career_media_ids', type_=ARRAY(Integer))).column_valued('career_media_id')
        summary = select(func.count(func.nullif(TrackedEntry.status, '')).label('list_count')).where(
            TrackedEntry.user_id == viewer.id, TrackedEntry.media_id == media_id).subquery()
    else:
        membership, bindings = membership_rows(viewer.id, known)
        summary = select(func.count(membership.c.status).label('list_count')).subquery()
    return await attach_contributor_editor_context(db, viewer, visible, summary=summary, bindings=bindings,
                                                   local_only=local_only)


async def read_window(db, viewer, works, *, media_type, list_scope, status, page, page_size, local_only=False):
    """Keep exact career membership while loading full editor state only for the selected window."""
    if not works:
        return [], 0, 0, False, False
    matched, bindings = membership_rows(viewer.id, works, local_only=local_only)
    predicates = []
    if media_type != 'all':
        predicates.append(matched.c.kind == media_type)
    if list_scope != 'all':
        predicates.append(matched.c.status.is_not(None) if list_scope == 'in' else matched.c.status.is_(None))
    if status:
        predicates.append(matched.c.status == status)
    eligible = select(matched).where(*predicates).cte('eligible_screen_works')
    summary = select(func.count(matched.c.status).label('list_count'),
        select(func.count()).select_from(eligible).scalar_subquery().label('total'),
        select(eligible.c.ordinal).where(eligible.c.kind == 'series', eligible.c.tmdb_id.is_not(None))
        .exists().label('has_series')).subquery()
    start = (page - 1) * page_size
    window = select(eligible.c.ordinal, eligible.c.media_id).order_by(eligible.c.ordinal).offset(start).limit(page_size).subquery()
    statement = editor_window(viewer.id, Media.id == window.c.media_id, source=summary.outerjoin(window, true())
        ).add_columns(summary.c.list_count, summary.c.total, summary.c.has_series, window.c.ordinal).order_by(window.c.ordinal)
    rows = (await db.execute(statement, bindings)).all()
    selected = []
    for cached, entry, favorite, available, desired, list_count, total, has_series, ordinal in rows:
        if ordinal is not None:
            work = works[ordinal]
            apply_editor_context(work, cached, entry, favorite, available=available, desired=desired, include_background=False)
            selected.append(work)
    return selected, list_count, total, start + page_size < total, has_series

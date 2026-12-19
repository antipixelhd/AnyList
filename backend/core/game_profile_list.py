"""Compact membership and window selection for Games profiles."""

from collections import Counter

from sqlalchemy import case, func, literal, select, union_all

from core import list_categories
from models.catalogue import CatalogueEntity
from models.games import GameChildState, GameEntry, GameFavorite


def memberships(user_id):
    entries = select(GameEntry.work_id, GameEntry.status, GameEntry.score, GameEntry.total_seconds,
        GameEntry.updated_at, literal(None).label('base_work_id')).where(GameEntry.user_id == user_id)
    children = select(GameChildState.work_id, GameChildState.status, GameChildState.score,
        literal(None).label('total_seconds'), GameChildState.updated_at, GameChildState.base_work_id).where(
        GameChildState.user_id == user_id, GameChildState.base_entry_id.is_not(None))
    return union_all(entries, children).subquery()


async def index_rows(db, user_id, limit):
    members = memberships(user_id)
    title_order = func.row_number().over(order_by=(func.lower(CatalogueEntity.name), members.c.work_id))
    favorite = select(GameFavorite.work_id).where(GameFavorite.user_id == user_id,
        GameFavorite.work_id == members.c.work_id).exists()
    rows = (await db.execute(select(members.c.work_id, func.lower(CatalogueEntity.name), members.c.status,
        members.c.score, members.c.total_seconds, members.c.updated_at,
        func.substr(CatalogueEntity.attributes['release_date'].astext, 1, 4),
        CatalogueEntity.attributes['genres'], favorite, members.c.base_work_id, title_order)
        .join(CatalogueEntity, CatalogueEntity.id == members.c.work_id).order_by(members.c.work_id).limit(limit + 1))).all()
    if len(rows) > limit:
        return None
    return [(identifier, title, status, score, seconds, updated.isoformat() if updated else None,
        year if year and len(year) == 4 and year.isdigit() else None,
        [genre for genre in genres if isinstance(genre, str)] if isinstance(genres, list) else [],
        bool(favorite), base, rank)
        for identifier, title, status, score, seconds, updated, year, genres, favorite, base, rank in rows]


async def prepared_page(db, user_id, rows, *, status, sort, genre, year, favorites, complete, grouped, offset, limit):
    status_counts = Counter(row[2] for row in rows)
    presentation = await list_categories.read(db, user_id, counts=status_counts)
    matches = [row for row in rows if (not status or row[2] == status) and (not genre or genre in row[7])
               and (not year or year == row[6]) and (not favorites or row[8])]
    group_counts = Counter(row[2] for row in matches) if grouped else {}
    # Input arrives in work-ID order. Stable sorts preserve that final tie-break.
    if sort == 'title':
        matches.sort(key=lambda row: row[10])
    else:
        column = {'score': 3, 'progress': 4, 'updated': 5}[sort]
        matches.sort(key=lambda row: (row[column] is not None, row[column]), reverse=True)
    if grouped:
        position = {category.id: index for index, category in enumerate(presentation.categories)}
        matches.sort(key=lambda row: position.get(row[2], len(position)))
    total = len(matches)
    window = matches if complete else matches[offset:offset + limit]
    return [row[0] for row in window], {
        'category_presentation': presentation, 'total': total, 'offset': 0 if complete else offset,
        'limit': total if complete else limit, 'status_counts': status_counts, 'group_counts': group_counts,
        'genres': sorted({label for row in rows for label in row[7]}),
        'years': sorted({row[6] for row in rows if row[6]}, reverse=True),
    }


async def live_page(db, user_id, *, status, sort, q, genre, year, favorites, complete, grouped, offset, limit):
    # List expansions retain their own status, title and score for sorting.
    members = memberships(user_id)
    status_counts = dict((await db.execute(select(members.c.status, func.count()).group_by(members.c.status))).all())
    facets = (await db.execute(select(CatalogueEntity.attributes['genres'],
        func.substr(CatalogueEntity.attributes['release_date'].astext, 1, 4))
        .join(members, members.c.work_id == CatalogueEntity.id).distinct())).all()
    genres = sorted({genre for values, _ in facets if isinstance(values, list) for genre in values if isinstance(genre, str)})
    years = sorted({value for _, value in facets if value and len(value) == 4 and value.isdigit()}, reverse=True)
    query = select(members.c.work_id).join(CatalogueEntity, CatalogueEntity.id == members.c.work_id)
    if status:
        query = query.where(members.c.status == status)
    if q.strip():
        query = query.where(CatalogueEntity.name.icontains(q.strip(), autoescape=True))
    if genre:
        query = query.where(CatalogueEntity.attributes['genres'].contains([genre]))
    if year:
        query = query.where(CatalogueEntity.attributes['release_date'].astext.startswith(year, autoescape=True))
    if favorites:
        query = query.where(members.c.work_id.in_(select(GameFavorite.work_id).where(GameFavorite.user_id == user_id)))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    ordering = {'title': func.lower(CatalogueEntity.name).asc(),
                'score': members.c.score.desc().nullslast(),
                'progress': members.c.total_seconds.desc().nullslast(),
                'updated': members.c.updated_at.desc()}[sort]
    group_counts = {}
    if grouped:
        filtered = query.with_only_columns(members.c.status).subquery()
        group_counts = dict((await db.execute(select(filtered.c.status, func.count()).group_by(filtered.c.status))).all())
    presentation = await list_categories.read(db, user_id, counts=status_counts)
    group_order = case({category.id: index for index, category in enumerate(presentation.categories)}, value=members.c.status, else_=6)
    ordered = query.order_by(*([group_order] if grouped else []), ordering, members.c.work_id)
    ids = list(await db.scalars(ordered if complete else ordered.offset(offset).limit(limit)))
    return ids, {'category_presentation': presentation, 'total': total, 'offset': 0 if complete else offset,
        'limit': total if complete else limit, 'status_counts': status_counts, 'group_counts': group_counts,
        'genres': genres, 'years': years}

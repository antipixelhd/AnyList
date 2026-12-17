"""Compact Favorites projections, including independent and legacy screen favorites."""

import json
import os

from sqlalchemy import case, cast, func, select, true
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from core import profile_documents, read_models
from core.config import settings
from core.media_images import IMAGE_POLICY_VERSION
from core.tracking_access import authorize_profile_context, profile_context_query
from core.tracking_projection import is_anime_data
from models import Media, User
from models.catalogue import CatalogueEntity
from models.games import GameFavorite
from models.tracking import MediaFavorite, TrackedEntry, TrackingPreferences


NAMESPACE = 'profile_favorites'
CAP = 1000
MAX_BYTES = 256 * 1024


def enabled():
    return settings.profile_favorites_read_model is True or (
        settings.profile_favorites_read_model is None and os.getenv('PREVIEW_SLOT') == 'beta')


async def screen_cards(db: AsyncSession, user_id: int, show_anime: bool, *, prepare=False) -> list[dict] | None:
    ids = select(MediaFavorite.media_id).where(MediaFavorite.user_id == user_id).union(
        select(TrackedEntry.media_id).where(TrackedEntry.user_id == user_id, TrackedEntry.favorite.is_(True))
    ).subquery()
    data = Media.tmdb_data
    gallery = data['_anylist_images']
    visibility = ('genres', 'origin_country', 'production_countries', 'original_language')
    projection = [
        Media.id, Media.title, Media.media_type, Media.poster_path,
        gallery['version'].label('poster_version'), gallery['primary_poster'].as_string().label('primary_poster'),
    ]
    if not show_anime or prepare:
        projection.extend(data[key].label(key) for key in visibility)
    query = select(*projection).join(ids, ids.c.media_id == Media.id)
    rows = (await db.execute(query.limit(CAP + 1) if prepare else query)).mappings().all()
    if prepare and len(rows) > CAP:
        return None
    stored_order = await db.scalar(select(TrackingPreferences.favorite_order).where(TrackingPreferences.user_id == user_id))
    positions = {media_id: index for index, media_id in enumerate(stored_order or [])}
    cards = []
    for row in sorted(rows, key=lambda row: (positions.get(row['id'], len(positions)), row['id'])):
        anime = (not show_anime or prepare) and is_anime_data({key: row[key] for key in visibility})
        if not show_anime and anime:
            continue
        poster = row['primary_poster'] if row['poster_version'] == IMAGE_POLICY_VERSION else None
        cards.append(dict(id=row['id'], type=row['media_type'].value, title=row['title'], poster=poster or row['poster_path']))
        if prepare:
            cards[-1]['anime'] = anime
    return cards


async def game_cards(db: AsyncSession, user_id: int, offset: int, limit: int = 50) -> dict:
    total = select(func.count().label('total_count')).select_from(GameFavorite).where(
        GameFavorite.user_id == user_id).subquery()
    page = (select(CatalogueEntity.id, CatalogueEntity.name, CatalogueEntity.image_url, GameFavorite.position)
        .join(GameFavorite, GameFavorite.work_id == CatalogueEntity.id)
        .where(GameFavorite.user_id == user_id, CatalogueEntity.kind == 'game')
        .order_by(GameFavorite.position.asc().nullslast(), GameFavorite.work_id)
        .offset(offset).limit(limit).subquery())
    # Keep the count when the requested page is empty or beyond the last row.
    rows = (await db.execute(
        select(total.c.total_count, page.c.id, page.c.name, page.c.image_url)
        .select_from(total.outerjoin(page, true()))
        .order_by(page.c.position.asc().nullslast(), page.c.id)
    )).all()
    return {
        'total': rows[0].total_count,
        'items': [dict(id=row.id, type='game', title=row.name, poster=row.image_url)
                  for row in rows if row.id is not None],
    }


def with_cards(query, variant, include, offset=0, limit=50, *, identity_sql='CAST(users.id AS text)'):
    document = read_models.current_profile_document(NAMESPACE, variant, IMAGE_POLICY_VERSION, identity_sql=identity_sql)
    payload = document.c.payload
    if variant == 'game':
        offset = min(offset, CAP)
        cards = payload['cards']
        payload = case((func.jsonb_typeof(cards) == 'array', func.jsonb_build_object(
            'total', func.jsonb_array_length(cards),
            'items', func.jsonb_path_query_array(cards, cast('$[$start to $end]', JSONPATH),
                func.jsonb_build_object('start', offset, 'end', offset + limit - 1)),
        )))
        query = query.add_columns(document.c.payload.is_not(None).label('game_prepared'))
    return query.outerjoin(document, include).add_columns(payload.label(variant))


async def resolve_screen(db, background, row, prepared):
    section = row.screen if prepared else None
    if section is None or section['cards'] is None:
        screen = await screen_cards(db, row.id, row.show_anime)
    else:
        screen = [{key: value for key, value in card.items() if key != 'anime'}
                  for card in section['cards'] if row.show_anime or not card['anime']]
    if prepared and section is None:
        background.add_task(build, db.bind, row.id, 'screen')
    return screen


async def resolve_game(db, background, row, prepared, offset=0, limit=50):
    section = row.game if prepared else None
    if section is None:
        section = await game_cards(db, row.id, offset, limit)
    if prepared and not row.game_prepared:
        background.add_task(build, db.bind, row.id, 'game')
    return section


async def read_prepared(db, background, username, viewer, show_screen, show_games, game_offset):
    from core.game_access import allowed

    query = with_cards(profile_context_query(username, viewer), 'screen',
                       true() if show_screen or not viewer else User.id != viewer.id)
    if allowed(viewer):
        query = with_cards(query, 'game', true() if show_games else User.id != viewer.id, game_offset)
    row = (await db.execute(query)).one_or_none()
    header = authorize_profile_context(row, viewer)
    owner = header['owner']
    screen, games = [], None
    if show_screen or not owner:
        screen = await resolve_screen(db, background, row, True)
    if allowed(viewer) and (show_games or not owner):
        games = await resolve_game(db, background, row, True, game_offset)
    return {'profile': header, 'screen': screen, 'games': games}


async def build(engine, user_id, variant):
    key = read_models.DocumentKey(NAMESPACE, str(user_id), variant, IMAGE_POLICY_VERSION)
    async def load(db):
        source = read_models.Source(f'profile_favorite_{variant}', user_id)
        if variant == 'screen':
            cards = await screen_cards(db, user_id, True, prepare=True)
            entity_scope = 'media'
        else:
            page = await game_cards(db, user_id, 0, CAP)
            cards = page['items'] if len(page['items']) == page['total'] else None
            entity_scope = 'entity'
        if cards is not None and len(json.dumps(cards, ensure_ascii=False).encode()) > MAX_BYTES:
            cards = None
        sources = [source, *(read_models.Source(entity_scope, card['id']) for card in cards or ())]
        return {'cards': cards}, sources

    await profile_documents.build(engine, user_id, key, load)

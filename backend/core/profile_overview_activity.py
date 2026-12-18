"""Prepared public activity cards for the profile Overview."""

import json
from datetime import date

from fastapi.encoders import jsonable_encoder
from sqlalchemy import case, func, select

from core import game_activity, list_categories, profile_documents, tracking_projection
from core.activity_ratings import attach_series_ratings
from core.media_images import IMAGE_POLICY_VERSION
from core.read_models import DocumentKey, Source, current_profile_document
from models import GlobalSettings, Media
from models.tracking import TrackingActivity


SCREEN_VERSION = IMAGE_POLICY_VERSION
GAME_VERSION = IMAGE_POLICY_VERSION + 1
VERSION = SCREEN_VERSION
MAX_BYTES = 256 * 1024


def version_for(variant):
    return GAME_VERSION if variant == 'game' else SCREEN_VERSION


async def screen_rows(db, owner_id):
    return (await db.execute(
        select(TrackingActivity, Media).join(Media, Media.id == TrackingActivity.media_id)
        .where(TrackingActivity.user_id == owner_id)
        .order_by(TrackingActivity.created_at.desc(), TrackingActivity.id.desc()).limit(60)
    )).all()


async def screen_cards(db, owner_id, rows, *, show_anime, today):
    rows = rows if show_anime else [row for row in rows if not tracking_projection.is_anime(row[1])]
    cards = tracking_projection.activity_data(rows, limit=12, today=today)
    await attach_series_ratings(db, cards, owner_id=owner_id)
    for card in cards:
        card['media'] = {key: card['media'][key] for key in ('id', 'type', 'title', 'poster')}
    return cards


def current(payload, today):
    return payload is not None and (payload['due'] is None or today.isoformat() < payload['due'])


def usable(payload):
    return current(payload, date.today()) and payload['cards'] is not None


def with_activity(query, variant, include, *, identity_sql='CAST(users.id AS text)'):
    label = f'{variant}_activity'
    document = current_profile_document('profile_overview', label, version_for(variant), identity_sql=identity_sql)
    payload = document.c.payload
    if variant == 'screen':
        visible = case((GlobalSettings.show_anime.is_(True), payload['cards']), else_=payload['filtered'])
        payload = case((payload.is_not(None), func.jsonb_build_object('cards', visible, 'due', payload['due'])))
    return query.outerjoin(document, include).add_columns(payload.label(label))


async def read(db, background, owner_id, payload, variant, *, show_anime, prepared):
    today = date.today()
    fresh = current(payload, today)
    if fresh and payload['cards'] is not None:
        return payload['cards']
    if variant == 'screen':
        rows = await screen_rows(db, owner_id)
        cards = await screen_cards(db, owner_id, rows, show_anime=show_anime, today=today)
    else:
        cards = await game_activity.rows(db, [owner_id], limit=12)
    if prepared and not fresh:
        background.add_task(build, db.bind, owner_id, variant)
    return cards


def game_display(cards, row):
    labels = {category.id: category.label for category in list_categories.resolve(preferences=row.preferences).categories}
    return [{**card, 'username': row.username, 'display_name': row.activity_display_name or row.username,
             'has_avatar': bool(row.avatar_path), 'status_label': labels[card['status']]} for card in cards]


async def build(engine, owner_id, variant):
    key = DocumentKey('profile_overview', str(owner_id), f'{variant}_activity', version_for(variant))
    today = date.today()

    async def load(db):
        source = Source(f'profile_activity_{variant}', owner_id)
        due = None
        filtered = None
        if variant == 'screen':
            rows = await screen_rows(db, owner_id)
            cards = await screen_cards(db, owner_id, rows, show_anime=True, today=today)
            filtered = await screen_cards(db, owner_id, rows, show_anime=False, today=today)
            sources = [Source('media', media.id) for _, media in rows]
            future = [str(season['air_date'])[:10] for _, media in rows
                      if media.media_type.value == 'series'
                      for season in ((media.tmdb_data or {}).get('seasons') or [])
                      if isinstance(season, dict) and (season.get('season_number') or 0) > 0
                      and season.get('air_date') and str(season['air_date'])[:10] > today.isoformat()]
            due = min(future, default=None)
        else:
            cards = await game_activity.rows(db, [owner_id], limit=12)
            sources = [Source('entity', card['media']['id']) for card in cards]
            for card in cards:
                for field in ('username', 'display_name', 'has_avatar', 'status_label'):
                    del card[field]
        payload = jsonable_encoder({'cards': cards, 'filtered': filtered, 'due': due})
        if len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_BYTES:
            return {'cards': None, 'filtered': None, 'due': None}, [source, *sources]
        return payload, [source, *sources]

    await profile_documents.build(engine, owner_id, key, load, usable=lambda payload: current(payload, today))

"""Typed detail relations, collection entries and provider recommendations.

Catalogue reads never create tracked titles. Provider-only screen titles resolve
through the existing discovery route when the user chooses one.
"""
from datetime import datetime, timedelta, timezone
import re

from sqlalchemy import func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB

from core.catalogue_normalize import image
from core.catalog_search import title_vote_count, matches_result_filters
from core.game_release_bundles import EDITION_TYPE as RELEASE_BUNDLE_EDITION, original_ids as release_original_ids
from models import Media
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, CatalogueLegacyLink, CatalogueRelationship


def genre_names(values=None, ids=None):
    from core.browse import GENRES
    names = [value if isinstance(value, str) else value.get('name')
             for value in values or [] if isinstance(value, (str, dict))]
    names.extend(GENRES.get(native) for native in ids or [])
    return list(dict.fromkeys(name.strip() for name in names if isinstance(name, str) and name.strip()))


def tmdb_image(path):
    if isinstance(path, str) and re.fullmatch(r'/[A-Za-z0-9_.-]+\.(jpg|png|webp)', path):
        return 'https://image.tmdb.org/t/p/w500' + path
    return image(path)


def unique(rows, excluded=()):
    seen = set(excluded)
    result = []
    for row in rows:
        key = (row['type'], row['url'])
        if key not in seen:
            seen.add(key)
            result.append(row)
    return result


def relationship_edges(work_id):
    return select(CatalogueRelationship).where(or_(
        CatalogueRelationship.source_id == work_id, CatalogueRelationship.target_id == work_id))


async def catalogue_related(db, work_id, kind, *, edges=None):
    if work_id is None:
        return {'relations': [], 'similar': []}
    if edges is None:
        edges = list(await db.scalars(relationship_edges(work_id).order_by(CatalogueRelationship.id)))
    ids = {edge.target_id if edge.source_id == work_id else edge.source_id for edge in edges}
    targets = {row.id: row for row in await db.scalars(select(CatalogueEntity).where(CatalogueEntity.id.in_(ids)))} if ids else {}
    release_bundles = await release_original_ids(db, {target.id for target in targets.values()
        if target.kind == 'game' and (target.attributes or {}).get('game_class') == 'bundle'}) if kind == 'game' else {}
    groups = {row.id: row for row in targets.values() if row.kind in ('book_series', 'game_collection')}
    memberships = list(await db.scalars(select(CatalogueRelationship).where(
        CatalogueRelationship.target_id.in_(groups), CatalogueRelationship.relation == 'series_member',
        CatalogueRelationship.source_id != work_id).order_by(CatalogueRelationship.id))) if groups else []
    member_ids = {edge.source_id for edge in memberships}
    if member_ids:
        targets.update({row.id: row for row in await db.scalars(select(CatalogueEntity).where(CatalogueEntity.id.in_(member_ids)))})
    # Books without provider recommendations can use other cached works by the
    # same author. This never crosses into screen adaptations or games.
    author_books = []
    if kind == 'book':
        authors = select(CatalogueCredit.contributor_id).where(CatalogueCredit.work_id == work_id, CatalogueCredit.role == 'author')
        author_books = list(await db.scalars(select(CatalogueEntity).join(CatalogueCredit,
            CatalogueCredit.work_id == CatalogueEntity.id).where(CatalogueEntity.kind == 'book',
            CatalogueEntity.id != work_id, CatalogueCredit.role == 'author', CatalogueCredit.contributor_id.in_(authors))
            .distinct().order_by(CatalogueEntity.id.desc()).limit(40)))
        targets.update({row.id: row for row in author_books})
    links = dict((await db.execute(select(CatalogueLegacyLink.entity_id, CatalogueLegacyLink.media_id)
        .where(CatalogueLegacyLink.entity_id.in_(targets)))).all()) if targets else {}
    identities = list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id.in_(targets)))) if targets else []
    native = {(row.entity_id, row.namespace): row.external_id for row in identities}
    vote_counts = {}
    runtimes = {}
    for kind in ('movie', 'series'):
        by_native = {int(value):entity_id for (entity_id, namespace), value in native.items() if namespace == 'tmdb.' + kind and value.isdecimal()}
        if by_native:
            from models.base import MediaType
            for media in await db.scalars(select(Media).where(Media.media_type == MediaType(kind), Media.tmdb_id.in_(by_native))):
                links[by_native[media.tmdb_id]] = media.id
                vote_counts[by_native[media.tmdb_id]] = title_vote_count(media.tmdb_data or {})
                runtimes[by_native[media.tmdb_id]] = media.runtime or (media.tmdb_data or {}).get("runtime")

    def card(target):
        if target.kind not in ('movie', 'series', 'game', 'book') or target.id == work_id or (target.attributes or {}).get('adult'):
            return None
        if kind=='game' and target.kind=='game':
            from core.game_types import capabilities
            caps = capabilities(target.attributes)
            if not caps.independent or caps.game_class == 'port' or target.id in release_bundles:
                return None
        url = f'/title/{links[target.id]}' if target.id in links else None
        if target.kind in ('game', 'book'):
            url = f'/{"games" if target.kind == "game" else "books"}/{target.id}'
        elif not url:
            provider_id = native.get((target.id, 'tmdb.' + target.kind))
            if provider_id and provider_id.isdecimal():
                url = f'/discover-title?type={target.kind}&id={provider_id}'
            else:
                provider_id = native.get((target.id, 'tvdb.' + target.kind))
                if provider_id and provider_id.isdecimal():
                    url = f'https://thetvdb.com/dereferrer/{target.kind}/{provider_id}'
        if not url:
            return None
        return {'id':target.id, 'title':target.name, 'type':target.kind, 'poster':image(target.image_url),
            'year':str((target.attributes or {}).get('release_date') or '')[:4],
            'genres':genre_names((target.attributes or {}).get('genres'), (target.attributes or {}).get('genre_ids')), 'url':url,
            'runtime':runtimes.get(target.id) or (target.attributes or {}).get('runtime'),
            'vote_count':vote_counts.get(target.id, title_vote_count(target.attributes or {}))}

    relations, similar, seen = [], [], set()
    for edge in edges:
        if edge.relation == 'version' and edge.attributes.get('edition_type') == RELEASE_BUNDLE_EDITION:
            continue
        if kind=='game' and edge.relation=='port':
            continue
        if kind=='game' and edge.target_id==work_id and edge.relation in ('dlc','expansion'):
            continue  # Playable children have their own bounded DLC projection.
        target = targets.get(edge.target_id if edge.source_id == work_id else edge.source_id)
        row = card(target) if target else None
        reverse = edge.target_id == work_id
        if not row or (target.id, edge.relation, reverse) in seen:
            continue
        seen.add((target.id, edge.relation, reverse))
        row.update(relation=edge.relation, reverse=reverse)
        if edge.relation == 'recommendation':
            if not reverse:
                (similar if target.kind == kind else relations).append(row)
        else:
            relations.append(row)
    for edge in memberships:
        target = targets.get(edge.source_id)
        row = card(target) if target else None
        if row:
            row.update(relation='series_member', reverse=False, label=groups[edge.target_id].name)
            relations.append(row)
    excluded = {(row['type'], row['url']) for row in relations}
    similar.extend(row for target in author_books if (row := card(target)))
    return {'relations':relations, 'similar':unique(similar, excluded)[:12]}


def related_pending(media):
    data = media.tmdb_data or {}
    cache = data.get('_anylist_related') or {}
    collection = data.get('belongs_to_collection') or {}
    return bool(media.tmdb_id and (
        (collection.get('id') and (cache.get('collection') or {}).get('id') != collection.get('id')) or
        ('recommendations' not in data and 'recommendations' not in cache)))


async def screen_related(db, media, details, *, min_runtime=0, excluded_genres=()):
    data = media.tmdb_data or {}
    cache = data.get('_anylist_related') or {}
    kind = media.media_type.value
    collection = cache.get('collection') or {}
    parts = collection.get('parts') or []
    recommendations = (cache.get('recommendations') or data.get('recommendations') or {}).get('results') or []
    ids = {row.get('id') for row in parts + recommendations if isinstance(row, dict) and isinstance(row.get('id'), int)}
    local_rows = {row.tmdb_id:row for row in await db.scalars(select(Media).where(
        Media.media_type == media.media_type, Media.tmdb_id.in_(ids)))} if ids else {}
    locals_ = {native: row.id for native, row in local_rows.items()}

    def card(raw):
        native = raw.get('id')
        actual_kind = {'tv':'series', 'movie':'movie', 'series':'series'}.get(raw.get('media_type'), kind)
        if not isinstance(native, int) or native <= 0 or native == media.tmdb_id or raw.get('adult') or actual_kind != kind:
            return None
        return {'id':locals_.get(native), 'tmdb_id':native, 'type':kind, 'title':raw.get('title') or raw.get('name') or '',
            'poster':tmdb_image(raw.get('poster_path')), 'year':str(raw.get('release_date') or raw.get('first_air_date') or '')[:4],
            'release_date':raw.get('release_date') or raw.get('first_air_date'),
            'genres':genre_names(raw.get('genres'), raw.get('genre_ids')) or genre_names(
                (local_rows[native].tmdb_data or {}).get('genres') if native in local_rows else None),
            'runtime':raw.get('runtime') or (local_rows[native].runtime or (local_rows[native].tmdb_data or {}).get('runtime') if native in local_rows else None),
            'vote_count':title_vote_count({**(local_rows[native].tmdb_data or {} if native in local_rows else {}), **raw}),
            'url':f'/title/{locals_[native]}' if native in locals_ else f'/discover-title?type={kind}&id={native}'}

    relations = list(details.get('relations') or [])
    if kind == 'movie' and collection.get('id') == (data.get('belongs_to_collection') or {}).get('id'):
        for raw in sorted(parts, key=lambda row: (row.get('release_date') or '9999', row.get('id') or 0)):
            if row := card(raw):
                date = raw.get('release_date')
                row.update(relation='series_member', reverse=False, label='Previous entry' if date and media.release_date and date < media.release_date else 'Next entry' if date and media.release_date and date > media.release_date else collection.get('name') or 'Same collection')
                relations.append(row)
    relations = unique(relations)
    excluded = {(row['type'], row['url']) for row in relations}
    candidates = [row for raw in recommendations if isinstance(raw, dict) and (row := card(raw))] + list(details.get('similar') or [])
    similar = unique([row for row in candidates if matches_result_filters(row, row['type'], min_runtime=min_runtime, excluded_genres=excluded_genres)], excluded)[:12]
    retry = 0
    try:
        retry = max(0, int((datetime.fromisoformat(cache.get('retry_after', '')) - datetime.now(timezone.utc)).total_seconds()) + 1)
    except (ValueError, TypeError):
        pass
    pending = related_pending(media)
    return {**details, 'relations':relations, 'similar':similar, 'related_pending':pending,
            'related_status': {'state':'deferred' if retry else 'pending' if pending else 'ready',
                               'error':cache.get('last_error') if retry else None, 'retry_after':retry}}


async def fill_screen_related(db, media, api_key):
    """Cache missing public metadata atomically without replacing other fields."""
    if not api_key or not related_pending(media):
        return
    from core import tmdb
    data = media.tmdb_data or {}
    cache = dict(data.get('_anylist_related') or {})
    # Failed lookups retry after a short cooldown instead of every page view.
    try:
        if datetime.fromisoformat(cache.get('retry_after', '')) > datetime.now(timezone.utc):
            return
    except (ValueError, TypeError):
        pass
    try:
        collection = data.get('belongs_to_collection') or {}
        if collection.get('id') and (cache.get('collection') or {}).get('id') != collection['id']:
            result = await tmdb.get_collection(collection['id'], api_key)
            if result.get('id') != collection['id'] or not isinstance(result.get('parts'), list):
                raise ValueError('Invalid collection response')
            cache['collection'] = result
        if 'recommendations' not in data and 'recommendations' not in cache:
            result = await (tmdb.get_movie_recommendations(media.tmdb_id, api_key) if media.media_type.value == 'movie' else tmdb.get_show_recommendations(media.tmdb_id, api_key))
            if not isinstance(result.get('results'), list):
                raise ValueError('Invalid recommendation response')
            cache['recommendations'] = result
        cache.pop('retry_after', None)
        cache.pop('last_error', None)
    except Exception as error:
        import httpx
        delay = 600
        limited = isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429
        if limited:
            from core.catalogue_providers import retry_after_seconds
            delay = max(delay, retry_after_seconds(error.response.headers.get('Retry-After',''),delay))
        cache['last_error'] = 'rate_limited' if limited else 'unavailable'
        cache['retry_after'] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
    await db.execute(update(Media).where(Media.id == media.id).values(tmdb_data=func.coalesce(Media.tmdb_data, literal({}, type_=JSONB)).op('||')({'_anylist_related':cache})))
    await db.commit()
    await db.refresh(media)

"""Local PostgreSQL reads for game browse, search, and hydration when IGDB is local."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Integer, String, cast, func, or_, select

from core.catalogue_providers import ProviderError
from core.game_browse_policy import accepts, evidence
from core.game_release_dates import in_range
from core.game_search import broader_query, matches_partial, normalized, rank
from core.game_types import INDEPENDENT, capabilities, mobile_platform, platform_group
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot

_GAME_CLASS_TO_TYPE = {
    'game': 0,
    'dlc': 1,
    'expansion': 2,
    'bundle': 3,
    'standalone_expansion': 4,
    'mod': 5,
    'episode': 6,
    'season': 7,
    'remake': 8,
    'remaster': 9,
    'expanded_game': 10,
    'port': 11,
    'fork': 12,
    'pack': 13,
    'update': 14,
}


def _positive(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _iso_to_epoch(value):
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value[:10])
    except ValueError:
        return None
    return int(datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc).timestamp())


def _is_inactive(attrs):
    return (
        attrs.get('source_active') is False
        or attrs.get('igdb_deleted') is True
        or bool(attrs.get('version_parent'))
    )


def _entity_genres(attrs):
    genre_filters = attrs.get('genre_filters') or {}
    raw_names = attrs.get('genres') or []
    result = []
    seen = set()
    for name in raw_names:
        if not isinstance(name, str) or not name:
            continue
        gid = genre_filters.get(name.casefold())
        if isinstance(gid, str) and gid.startswith('igdb.genre:'):
            if gid not in seen:
                seen.add(gid)
                result.append({'id': gid, 'name': name})
    if not result and isinstance(genre_filters, dict):
        for name_lower, gid in genre_filters.items():
            if isinstance(gid, str) and gid.startswith('igdb.genre:') and gid not in seen:
                seen.add(gid)
                result.append({'id': gid, 'name': name_lower.title()})
    return result


def _entity_platforms(attrs):
    raw_platforms = attrs.get('platforms') or []
    platforms, platform_ids, seen = [], [], set()
    for entry in raw_platforms:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get('id')
        if isinstance(raw_id, int) and raw_id > 0:
            pid = raw_id
        elif isinstance(raw_id, str) and raw_id.isdigit() and int(raw_id) > 0:
            pid = int(raw_id)
        else:
            continue
        platform_ids.append(f'igdb.platform:{pid}')
        group = entry.get('group') or platform_group({'id': pid, 'name': entry.get('name') or ''})
        identifier = 'pc' if group == 'PC' else f'igdb.platform:{pid}'
        if identifier not in seen:
            seen.add(identifier)
            platforms.append({
                'id': identifier,
                'name': 'PC' if group == 'PC' else entry.get('name'),
                'group': group,
            })
    return platforms, platform_ids


def entity_to_card(entity, igdb_id, *, expansions=False):
    attrs = entity.attributes or {}
    if _is_inactive(attrs) or attrs.get('mobile_only') is True:
        return None
    game_class = attrs.get('game_class') or 'game'
    if game_class not in INDEPENDENT and not (expansions and game_class == 'expansion'):
        return None
    if not capabilities(attrs).searchable and not (expansions and game_class == 'expansion'):
        return None
    platforms, platform_ids = _entity_platforms(attrs)
    release_date = attrs.get('release_date')
    return {
        'igdb_id': int(igdb_id),
        'type': 'game',
        'title': entity.name,
        'igdb_slug': attrs.get('igdb_slug'),
        'poster': entity.image_url,
        'release_date': release_date,
        'release_date_precision': attrs.get('release_date_precision'),
        'release_quarter': attrs.get('release_quarter'),
        'year': (release_date or '')[:4] or None,
        'game_class': game_class,
        'is_erotic': bool(attrs.get('is_erotic')),
        'mobile_only': False,
        'genres': _entity_genres(attrs),
        'platforms': platforms,
        'platform_ids': platform_ids,
        **evidence(attrs),
    }


def entity_to_raw(entity, igdb_id):
    """Build a minimal IGDB-shaped dict so existing card()/hydrate callers work."""
    attrs = entity.attributes or {}
    if _is_inactive(attrs):
        return None
    game_type = attrs.get('game_type')
    if game_type is None:
        game_type = _GAME_CLASS_TO_TYPE.get(attrs.get('game_class') or 'game', 0)
    genres = []
    for g in _entity_genres(attrs):
        gid_str = g['id'].split(':', 1)[-1]
        if gid_str.isdigit():
            genres.append({'id': int(gid_str), 'name': g['name']})
    platforms = []
    for p in attrs.get('platforms') or []:
        if not isinstance(p, dict):
            continue
        pid = p.get('id')
        if isinstance(pid, str) and pid.isdigit():
            pid = int(pid)
        if isinstance(pid, int) and pid > 0:
            entry = {'id': pid, 'name': p.get('name') or ''}
            if p.get('group') and p['group'] != 'Other':
                entry['platform_family'] = {'name': p['group']}
            platforms.append(entry)
    raw = {
        'id': int(igdb_id),
        'slug': attrs.get('igdb_slug'),
        'name': entity.name,
        'game_type': game_type,
        'genres': genres,
        'platforms': platforms,
    }
    if entity.image_url:
        raw['cover'] = {'url': entity.image_url}
    if attrs.get('is_erotic'):
        raw['themes'] = [42]
    epoch = _iso_to_epoch(attrs.get('release_date'))
    if epoch is not None:
        raw['first_release_date'] = epoch
    for key in ('rating_count', 'hypes', 'total_rating', 'keywords'):
        if attrs.get(key) is not None:
            raw[key] = attrs[key]
    return raw


def _searchable_names(entity):
    attrs = entity.attributes or {}
    names = [entity.name]
    for field in ('former_names', 'alternative_names'):
        for item in attrs.get(field) or ():
            if isinstance(item, str) and item:
                names.append(item)
            elif isinstance(item, dict) and isinstance(item.get('name'), str) and item['name']:
                names.append(item['name'])
    return names


def _matches_query(q, entity):
    q_norm = normalized(q)
    if not q_norm:
        return True
    for name in _searchable_names(entity):
        if q_norm in normalized(name) or matches_partial(q, name):
            return True
    return False


def _best_rank(q, entity):
    return max((rank(q, name) for name in _searchable_names(entity)), default=0)


def _is_exact_match(q, entity):
    q_norm = normalized(q)
    return bool(q_norm) and any(normalized(name) == q_norm for name in _searchable_names(entity))


def _reveal_signal(entity, *, has_steam=False):
    """3.4.2 Announced games: mild tie-break boost for >=2 hypes plus corroborating evidence."""
    attrs = entity.attributes or {}
    hypes = attrs.get('hypes') or 0
    if not isinstance(hypes, (int, float)) or hypes < 2:
        return 0
    corroborated = bool(
        has_steam
        or attrs.get('companies')
        or attrs.get('involved_companies')
        or attrs.get('franchises')
        or attrs.get('collections')
        or attrs.get('steam_app_ids')
    )
    return 1 if corroborated else 0


async def local_facets(sessions):
    """Read game browse facets from local cache or derive from local game entities."""
    async with sessions() as db:
        cached = (
            await db.execute(
                select(MetadataSnapshot.external_id, MetadataSnapshot.payload).where(
                    MetadataSnapshot.provider == 'igdb',
                    MetadataSnapshot.kind == 'game_browse_refs',
                    MetadataSnapshot.external_id.in_(('genres', 'platforms')),
                )
            )
        ).all()
        by_key = {ext_id: payload for ext_id, payload in cached if isinstance(payload, dict)}
        if 'genres' in by_key and 'platforms' in by_key:
            genre_rows = by_key['genres'].get('rows') or []
            platform_rows = by_key['platforms'].get('rows') or []
            groups = {name: [] for name in ('PC', 'PlayStation', 'Xbox', 'Nintendo', 'Other devices')}
            for row in platform_rows:
                if mobile_platform(row):
                    continue
                group = platform_group(row)
                label = group if group in groups else 'Other devices'
                if label != 'PC':
                    groups[label].append({'id': f'igdb.platform:{row["id"]}', 'name': row['name']})
            return {
                'genres': sorted(
                    [{'id': f'igdb.genre:{row["id"]}', 'name': row['name']} for row in genre_rows],
                    key=lambda row: row['name'].casefold(),
                ),
                'platform_groups': [
                    {
                        'id': {'PC': 'pc', 'PlayStation': 'playstation', 'Xbox': 'xbox', 'Nintendo': 'nintendo'}.get(name, 'other'),
                        'name': name,
                        'devices': sorted(devices, key=lambda row: row['name'].casefold()),
                    }
                    for name, devices in groups.items()
                ],
                'stale': False,
            }
        # Derive from local PostgreSQL game entities when ref cache is empty.
        rows = (
            await db.scalars(
                select(CatalogueEntity.attributes).where(CatalogueEntity.kind == 'game')
            )
        ).all()
    genres_map = {}
    groups = {name: {} for name in ('PC', 'PlayStation', 'Xbox', 'Nintendo', 'Other devices')}
    for attrs in rows:
        if not isinstance(attrs, dict) or _is_inactive(attrs):
            continue
        for g in _entity_genres(attrs):
            genres_map.setdefault(g['id'], g['name'])
        for p in attrs.get('platforms') or []:
            if not isinstance(p, dict):
                continue
            pid = p.get('id')
            name = p.get('name')
            if not pid or not isinstance(name, str) or not str(pid).isdigit():
                continue
            if mobile_platform({'id': int(pid), 'name': name}):
                continue
            group = p.get('group') or platform_group({'id': int(pid), 'name': name})
            label = group if group in groups else 'Other devices'
            if label != 'PC':
                groups[label].setdefault(f'igdb.platform:{pid}', name)
    return {
        'genres': sorted(
            [{'id': gid, 'name': name} for gid, name in genres_map.items()],
            key=lambda row: row['name'].casefold(),
        ),
        'platform_groups': [
            {
                'id': {'PC': 'pc', 'PlayStation': 'playstation', 'Xbox': 'xbox', 'Nintendo': 'nintendo'}.get(name, 'other'),
                'name': name,
                'devices': sorted(
                    [{'id': pid, 'name': pname} for pid, pname in devices.items()],
                    key=lambda row: row['name'].casefold(),
                ),
            }
            for name, devices in groups.items()
        ],
        'stale': False,
    }


async def local_games(sessions, identifiers=(), slugs=()):
    """Hydrate IGDB game cards from local PostgreSQL by ID or slug."""
    if identifiers and any(not _positive(identifier) for identifier in identifiers):
        raise ProviderError('invalid_request')
    if not identifiers and not slugs:
        return []
    if len(identifiers) + len(slugs) > 100:
        raise ProviderError('invalid_request')
    clauses = []
    if identifiers:
        clauses.append(CatalogueIdentity.external_id.in_([str(i) for i in set(identifiers)]))
    if slugs:
        clauses.append(CatalogueEntity.attributes['igdb_slug'].astext.in_(list(set(slugs))))
    async with sessions() as db:
        rows = (
            await db.execute(
                select(CatalogueEntity, CatalogueIdentity.external_id)
                .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
                .where(
                    CatalogueEntity.kind == 'game',
                    CatalogueIdentity.namespace == 'igdb.game',
                    or_(*clauses),
                )
            )
        ).all()
    result = []
    seen = set()
    for entity, ext_id in rows:
        if not ext_id.isdigit():
            continue
        igdb_id = int(ext_id)
        if igdb_id in seen:
            continue
        raw = entity_to_raw(entity, igdb_id)
        if raw is not None:
            seen.add(igdb_id)
            result.append(raw)
    return result


async def local_steam_games(sessions, appids):
    """Map Steam app IDs to local IGDB game dicts via CatalogueIdentity('steam.app')."""
    if len(appids) > 100 or any(not _positive(appid) for appid in appids):
        raise ProviderError('invalid_request')
    if not appids:
        return []
    steam_ids = [str(a) for a in set(appids)]
    async with sessions() as db:
        steam_rows = (
            await db.execute(
                select(CatalogueIdentity.external_id, CatalogueIdentity.entity_id).where(
                    CatalogueIdentity.namespace == 'steam.app',
                    CatalogueIdentity.external_id.in_(steam_ids),
                )
            )
        ).all()
        if not steam_rows:
            return []
        entity_ids = sorted({entity_id for _, entity_id in steam_rows})
        game_rows = (
            await db.execute(
                select(CatalogueEntity, CatalogueIdentity.external_id)
                .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
                .where(
                    CatalogueEntity.id.in_(entity_ids),
                    CatalogueEntity.kind == 'game',
                    CatalogueIdentity.namespace == 'igdb.game',
                )
            )
        ).all()
    by_entity = {}
    for entity, ext_id in game_rows:
        if ext_id.isdigit():
            raw = entity_to_raw(entity, int(ext_id))
            if raw is not None:
                by_entity[entity.id] = raw
    return [
        {'uid': uid, 'game': by_entity[entity_id]}
        for uid, entity_id in steam_rows
        if entity_id in by_entity
    ]


async def local_catalogue_feed(
    sessions,
    sort,
    *,
    offset=0,
    genres=(),
    platforms=(),
    start=None,
    end=None,
    q='',
    search_mode=0,
    ascending=False,
    released_before=None,
    policy=None,
):
    """Serve game browse and search feeds directly from local PostgreSQL."""
    if sort not in {'newest', 'popular'} or isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10000:
        raise ProviderError('invalid_request')
    if len(genres) + len(platforms) > 250 or any(not _positive(identifier) for identifier in [*genres, *platforms]) or len(q) > 100:
        raise ProviderError('invalid_request')
    if type(search_mode) is not int or search_mode not in (0, 1) or search_mode and not broader_query(q):
        raise ProviderError('invalid_request')
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
        if first and last and first > last or any(d and not 1900 <= d.year <= 2200 for d in (first, last)):
            raise ValueError()
    except (ValueError, TypeError):
        raise ProviderError('invalid_request') from None
    if sort == 'newest' and not ascending and not last and (not first or first <= date.today()):
        last = date.today()
    cutoff = released_before or (last.isoformat() if sort == 'newest' and last and not end else None)

    genre_set = {f'igdb.genre:{g}' for g in genres}
    platform_set = {f'igdb.platform:{p}' for p in platforms}
    rule = policy or {}

    stmt = (
        select(CatalogueEntity, CatalogueIdentity.external_id)
        .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
        .where(
            CatalogueEntity.kind == 'game',
            CatalogueIdentity.namespace == 'igdb.game',
        )
    )
    mode = search_mode
    if q:
        q_clean = q.strip()
        tokens = [tok for tok in normalized(q_clean).split() if len(tok) >= 2]
        async def _query_local_text(term, *, is_broader=False):
            q_tokens = [tok for tok in normalized(term).split() if len(tok) >= 2]
            sub = (
                select(CatalogueEntity, CatalogueIdentity.external_id)
                .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
                .where(
                    CatalogueEntity.kind == 'game',
                    CatalogueIdentity.namespace == 'igdb.game',
                )
            )
            if q_tokens:
                # Exact normalized title & verified aliases alongside ordinary trigram candidates.
                clauses = [
                    func.lower(CatalogueEntity.name) == term.casefold(),
                    CatalogueEntity.name.ilike(f'%{q_tokens[0]}%'),
                    cast(CatalogueEntity.attributes['former_names'], String).ilike(f'%{q_tokens[0]}%'),
                    cast(CatalogueEntity.attributes['alternative_names'], String).ilike(f'%{q_tokens[0]}%'),
                ]
                if len(q_tokens) > 1 and not is_broader:
                    clauses.append(CatalogueEntity.name.ilike(f'%{q_clean}%'))
                sub = sub.where(or_(*clauses))
            sub = sub.limit(1000)
            async with sessions() as db:
                return (await db.execute(sub)).all()

        effective_q = broader_query(q_clean) if mode else q_clean
        candidates = await _query_local_text(effective_q or q_clean, is_broader=bool(mode))
    else:
        rating_expr = func.coalesce(cast(CatalogueEntity.attributes['rating_count'].astext, Integer), 0)
        hypes_expr = func.coalesce(cast(CatalogueEntity.attributes['hypes'].astext, Integer), 0)
        rel_expr = CatalogueEntity.attributes['release_date'].astext
        if sort == 'popular':
            stmt = stmt.order_by(rating_expr.desc(), hypes_expr.desc(), CatalogueEntity.id.asc())
        elif ascending:
            stmt = stmt.order_by(rel_expr.asc().nullslast(), CatalogueEntity.id.asc())
        else:
            stmt = stmt.order_by(rel_expr.desc().nullslast(), CatalogueEntity.id.asc())
        stmt = stmt.limit(min(offset + 500, 10500))
        async with sessions() as db:
            candidates = (await db.execute(stmt)).all()

    def _collect(raw_candidates, *, require_partial=False):
        out = []
        seen_ids = set()
        for entity, ext_id in raw_candidates:
            if not ext_id.isdigit():
                continue
            igdb_id = int(ext_id)
            if igdb_id in seen_ids:
                continue
            value = entity_to_card(entity, igdb_id, expansions=bool(q))
            if not value:
                continue
            if q:
                if require_partial:
                    if not any(matches_partial(q, name) for name in _searchable_names(entity)):
                        continue
                elif not _matches_query(q, entity):
                    continue
            else:
                if not accepts(value, rule):
                    continue
            if genre_set and not genre_set.intersection(g['id'] for g in value['genres']):
                continue
            if platform_set and not platform_set.intersection(value['platform_ids']):
                continue
            if not in_range(value, start, end, released_before=cutoff):
                continue
            seen_ids.add(igdb_id)
            out.append((entity, value))
        return out

    matched = _collect(candidates, require_partial=bool(mode))
    # One bounded broader prefix pass on exhausted Games search with 0 eligible results after filters.
    if q and offset == 0 and not mode and not matched and (broader := broader_query(q.strip())):
        mode = 1
        broader_candidates = await _query_local_text(broader, is_broader=True)
        matched = _collect(broader_candidates, require_partial=True)

    if q:
        steam_entities = set()
        if matched:
            entity_ids = [entity.id for entity, _ in matched]
            async with sessions() as db:
                steam_entities = set(
                    (
                        await db.scalars(
                            select(CatalogueIdentity.entity_id).where(
                                CatalogueIdentity.namespace == 'steam.app',
                                CatalogueIdentity.entity_id.in_(entity_ids),
                            )
                        )
                    ).all()
                )
        matched.sort(
            key=lambda pair: (
                0 if _is_exact_match(q, pair[0]) else 1,
                -_best_rank(q, pair[0]),
                -_reveal_signal(pair[0], has_steam=pair[0].id in steam_entities),
                -(pair[1].get('rating_count') or 0),
                -(pair[1].get('hypes') or 0),
                pair[1]['igdb_id'],
            )
        )

    page_slice = matched[offset:offset + 100]
    rows = [{**value, 'source_rank': offset + idx + 1} for idx, (_, value) in enumerate(page_slice)]
    has_more = len(matched) > offset + len(page_slice)
    return {
        'data': {
            'rows': rows,
            'has_more': has_more,
            'next_offset': offset + len(page_slice),
            'search_mode': mode,
            'source': 'Local IGDB search' if q else 'Local IGDB catalogue',
        },
        'stale': False,
        'error': None,
        'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }


async def local_attention(sessions, *, sellers=False, offset=0):
    """Serve Trending / Top sellers attention feed from local PostgreSQL without IGDB calls."""
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10000:
        raise ProviderError('invalid_request')
    hypes_expr = func.coalesce(cast(CatalogueEntity.attributes['hypes'].astext, Integer), 0)
    rating_expr = func.coalesce(cast(CatalogueEntity.attributes['rating_count'].astext, Integer), 0)
    stmt = (
        select(CatalogueEntity, CatalogueIdentity.external_id)
        .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
        .where(
            CatalogueEntity.kind == 'game',
            CatalogueIdentity.namespace == 'igdb.game',
        )
        .order_by(hypes_expr.desc(), rating_expr.desc(), CatalogueEntity.id.asc())
        .limit(min(offset + 200, 10200))
    )
    async with sessions() as db:
        candidates = (await db.execute(stmt)).all()
    cards = []
    seen = set()
    for entity, ext_id in candidates:
        if not ext_id.isdigit():
            continue
        igdb_id = int(ext_id)
        if igdb_id in seen:
            continue
        value = entity_to_card(entity, igdb_id)
        if value:
            seen.add(igdb_id)
            cards.append(value)
    page_slice = cards[offset:offset + 100]
    rows = [{**value, 'source_rank': offset + idx + 1} for idx, value in enumerate(page_slice)]
    observed = int(datetime.now(timezone.utc).timestamp())
    return {
        'data': {
            'rows': rows,
            'source': 'Local IGDB catalogue' if not sellers else 'Local IGDB top sellers',
            'source_at': observed,
            'has_more': len(cards) > offset + len(page_slice),
            'next_offset': offset + len(page_slice),
        },
        'stale': False,
        'error': None,
        'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }


async def local_search(sessions, query, *, page=1, limit=20):
    """Serve CatalogueProviders.search('igdb', 'game', ...) from local PostgreSQL."""
    feed = await local_catalogue_feed(sessions, 'popular', offset=(page - 1) * limit, q=query)
    results = []
    for card in feed['data']['rows'][:limit]:
        results.append({
            'external_id': str(card['igdb_id']),
            'name': card['title'],
            'image_url': card['poster'],
            'release_date': card['release_date'],
            'release_date_precision': card['release_date_precision'],
            'release_quarter': card['release_quarter'],
            'game_class': card['game_class'],
            'is_erotic': card['is_erotic'],
        })
    return results

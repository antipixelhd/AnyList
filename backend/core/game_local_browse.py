"""Local PostgreSQL reads for game browse, search, and hydration when IGDB is local."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Boolean, Float, Integer, String, bindparam, cast, func, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY, insert as pg_insert

from core.catalogue_providers import ProviderError
from core.catalog_search import title_substring
from core.game_browse_policy import accepts, evidence
from core.game_release_dates import in_range
from core.game_search import broader_query, matches_partial, normalized, rank
from core.game_types import (
    INDEPENDENT,
    capabilities,
    igdb_game_class,
    mobile_platform,
    platform_group,
)
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueRelationship, MetadataSnapshot

# Ports fold into their canonical parent work (matching game_types.canonical_game)
# and never appear as standalone browse/search cards.
LOCAL_INDEPENDENT = INDEPENDENT - {'port'}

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


def _is_mobile_only(attrs):
    if attrs.get('mobile_only') is True:
        return True
    if attrs.get('mobile_only') is False:
        return False
    combined = [*(attrs.get('platforms') or ()), *(attrs.get('platform_evidence') or ())]
    return bool(combined) and all(mobile_platform(p) for p in combined)


def _has_inline_verified_parent(attrs):
    parent = attrs.get('parent_game')
    if isinstance(parent, dict):
        pid = parent.get('id')
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            pclass = parent.get('game_class') or igdb_game_class(parent)
            return pclass in LOCAL_INDEPENDENT
    return False


async def _verified_expansion_entity_ids(db, expansion_entities):
    """Verify expansions have an independent, active parent work (matching search_candidate).

    In catalogue ingestion (normalize_igdb), expansion relationships store:
      source_id = expansion entity, target_id = base game entity.
    """
    if not expansion_entities:
        return set()
    verified = {e.id for e in expansion_entities if _has_inline_verified_parent(e.attributes or {})}
    remaining = [e.id for e in expansion_entities if e.id not in verified]
    if not remaining:
        return verified
    parent_rows = (
        await db.execute(
            select(CatalogueRelationship.source_id, CatalogueEntity.attributes)
            .join(CatalogueEntity, CatalogueEntity.id == CatalogueRelationship.target_id)
            .where(
                CatalogueRelationship.source_id.in_(remaining),
                CatalogueRelationship.relation.in_(('expansion', 'dlc')),
                CatalogueRelationship.attributes['source_active'].astext.is_distinct_from('false'),
                CatalogueEntity.kind == 'game',
            )
        )
    ).all()
    for expansion_id, parent_attrs in parent_rows:
        pattrs = parent_attrs or {}
        if _is_inactive(pattrs) or _is_mobile_only(pattrs):
            continue
        pclass = pattrs.get('game_class') or 'game'
        if pclass in LOCAL_INDEPENDENT:
            verified.add(expansion_id)
    return verified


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
        if mobile_platform({'id': pid, 'name': entry.get('name') or ''}):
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


def entity_to_card(entity, igdb_id, *, expansions=False, verified_expansions=None):
    attrs = entity.attributes or {}
    if _is_inactive(attrs) or _is_mobile_only(attrs):
        return None
    game_class = attrs.get('game_class') or 'game'
    if game_class == 'port':
        return None
    if game_class == 'expansion':
        if not expansions:
            return None
        if verified_expansions is not None:
            if entity.id not in verified_expansions:
                return None
        elif not _has_inline_verified_parent(attrs):
            return None
    elif game_class not in LOCAL_INDEPENDENT:
        return None
    if not capabilities(attrs).searchable and game_class != 'expansion':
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
    if _is_inactive(attrs) or _is_mobile_only(attrs):
        return None
    game_class = attrs.get('game_class') or 'game'
    if game_class == 'port':
        return None
    game_type = attrs.get('game_type')
    if game_type is None:
        game_type = _GAME_CLASS_TO_TYPE.get(game_class, 0)
    genres = []
    for g in _entity_genres(attrs):
        gid_str = g['id'].split(':', 1)[-1]
        if gid_str.isdigit():
            genres.append({'id': int(gid_str), 'name': g['name']})
    platforms = []
    # Prefer normalized attrs['platforms'] (which includes qualifying PC/console ports);
    # fall back to platform_evidence only when normalized platforms are absent.
    source_platforms = attrs.get('platforms') or attrs.get('platform_evidence') or []
    for p in source_platforms:
        if not isinstance(p, dict):
            continue
        pid = p.get('id')
        if isinstance(pid, str) and pid.isdigit():
            pid = int(pid)
        if isinstance(pid, int) and pid > 0:
            entry = {'id': pid, 'name': p.get('name') or ''}
            if isinstance(p.get('platform_family'), dict):
                entry['platform_family'] = p['platform_family']
            elif p.get('group') and p['group'] != 'Other':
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
    from core.quick_search_intent import acronym_query_key, title_acronyms

    q_norm = normalized(q)
    if not q_norm:
        return True
    names = _searchable_names(entity)
    for name in names:
        if q_norm in normalized(name) or matches_partial(q, name):
            return True
    acr = acronym_query_key(q)
    if acr and acr in title_acronyms(entity.name, tuple(names[1:])):
        return True
    return False


def _best_rank(q, entity):
    from core.quick_search_intent import acronym_query_key, title_acronyms

    names = _searchable_names(entity)
    score = max((rank(q, name) for name in names), default=0)
    acr = acronym_query_key(q)
    if acr and acr in title_acronyms(entity.name, tuple(names[1:])):
        score = max(score, 76.0)
    return score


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


def _format_facets(genre_rows, platform_rows):
    groups = {name: [] for name in ('PC', 'PlayStation', 'Xbox', 'Nintendo', 'Other devices')}
    seen_platforms = set()
    for row in platform_rows:
        if mobile_platform(row):
            continue
        pid = row.get('id')
        name = row.get('name')
        if not _positive(pid) or not isinstance(name, str) or not name or pid in seen_platforms:
            continue
        seen_platforms.add(pid)
        group = platform_group(row)
        label = group if group in groups else 'Other devices'
        if label != 'PC':
            groups[label].append({'id': f'igdb.platform:{pid}', 'name': name})
    genres = []
    seen_genres = set()
    for row in genre_rows:
        gid = row.get('id')
        name = row.get('name')
        if _positive(gid) and isinstance(name, str) and name and gid not in seen_genres:
            seen_genres.add(gid)
            genres.append({'id': f'igdb.genre:{gid}', 'name': name})
    return {
        'genres': sorted(genres, key=lambda row: row['name'].casefold()),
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


async def local_facets(sessions, *, cached_only=False):
    """Read game browse facets from cached v1: refs, or derive in SQL and cache once."""
    async with sessions() as db:
        cached = (
            await db.execute(
                select(MetadataSnapshot.external_id, MetadataSnapshot.payload).where(
                    MetadataSnapshot.provider == 'igdb',
                    MetadataSnapshot.kind == 'game_browse_refs',
                    MetadataSnapshot.external_id.in_(('v1:genres', 'v1:platforms', 'genres', 'platforms')),
                )
            )
        ).all()
        by_key = {ext_id: payload for ext_id, payload in cached if isinstance(payload, dict)}
        genre_snap = by_key.get('v1:genres') or by_key.get('genres')
        platform_snap = by_key.get('v1:platforms') or by_key.get('platforms')
        if genre_snap is not None and platform_snap is not None:
            return _format_facets(genre_snap.get('rows') or [], platform_snap.get('rows') or [])

        if cached_only:
            return None
        # Cold fallback: aggregate distinct genres & platforms inside PostgreSQL
        # instead of loading hundreds of thousands of JSONB rows into Python.
        genre_sql_rows = (
            await db.execute(
                text(
                    """
                    SELECT DISTINCT
                           split_part(gf.value, ':', 2)::int AS id,
                           COALESCE(
                               (SELECT g_name FROM jsonb_array_elements_text(COALESCE(e.attributes->'genres', '[]'::jsonb)) g_name
                                WHERE lower(g_name) = gf.key LIMIT 1),
                               initcap(gf.key)
                           ) AS name
                    FROM catalogue_entities e,
                         jsonb_each_text(COALESCE(e.attributes->'genre_filters', '{}'::jsonb)) gf
                    WHERE e.kind = 'game'
                      AND COALESCE((e.attributes->>'source_active')::boolean, true) IS TRUE
                      AND gf.value ~ '^igdb\\.genre:[0-9]+$'
                    """
                )
            )
        ).all()
        platform_sql_rows = (
            await db.execute(
                text(
                    """
                    SELECT DISTINCT
                           (pl->>'id')::int AS id,
                           pl->>'name' AS name,
                           pl->>'group' AS grp
                    FROM catalogue_entities e,
                         jsonb_array_elements(COALESCE(e.attributes->'platforms', '[]'::jsonb)) pl
                    WHERE e.kind = 'game'
                      AND COALESCE((e.attributes->>'source_active')::boolean, true) IS TRUE
                      AND (pl->>'id') ~ '^[0-9]+$'
                      AND NULLIF(pl->>'name', '') IS NOT NULL
                    """
                )
            )
        ).all()
        genre_rows = [{'id': r.id, 'name': r.name} for r in genre_sql_rows if _positive(r.id) and r.name]
        platform_rows = [
            {
                'id': r.id,
                'name': r.name,
                **({'platform_family': {'name': r.grp}} if r.grp and r.grp != 'Other' else {}),
            }
            for r in platform_sql_rows
            if _positive(r.id) and r.name
        ]
        # Cache derived facets under GameSourceCache's v1: keys so repeat requests cost 1 row lookup.
        if genre_rows or platform_rows:
            stamp = datetime.now(timezone.utc).replace(tzinfo=None)
            expires = stamp + timedelta(days=1)
            for key, rows_payload in (('v1:genres', genre_rows), ('v1:platforms', platform_rows)):
                await db.execute(
                    pg_insert(MetadataSnapshot)
                    .values(
                        provider='igdb',
                        kind='game_browse_refs',
                        external_id=key,
                        payload={'rows': rows_payload},
                        coverage={'derived_local': True},
                        fetched_at=stamp,
                        expires_at=expires,
                    )
                    .on_conflict_do_update(
                        index_elements=['provider', 'kind', 'external_id'],
                        set_={'payload': {'rows': rows_payload}, 'fetched_at': stamp, 'expires_at': expires},
                    )
                )
            await db.commit()
    return _format_facets(genre_rows, platform_rows)


async def local_games(sessions, identifiers=(), slugs=()):
    """Hydrate IGDB game cards from local PostgreSQL by ID or slug."""
    if identifiers and any(not _positive(identifier) for identifier in identifiers):
        raise ProviderError('invalid_request')
    if not identifiers and not slugs:
        return []
    if len(identifiers) + len(slugs) > 100:
        raise ProviderError('invalid_request')
    rows = []
    async with sessions() as db:
        if identifiers:
            id_rows = (
                await db.execute(
                    select(CatalogueEntity, CatalogueIdentity.external_id)
                    .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
                    .where(
                        CatalogueEntity.kind == 'game',
                        CatalogueIdentity.namespace == 'igdb.game',
                        CatalogueIdentity.external_id.in_([str(i) for i in set(identifiers)]),
                    )
                )
            ).all()
            rows.extend(id_rows)
        if slugs:
            slug_rows = (
                await db.execute(
                    select(CatalogueEntity, CatalogueIdentity.external_id)
                    .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
                    .where(
                        CatalogueEntity.kind == 'game',
                        CatalogueIdentity.namespace == 'igdb.game',
                        CatalogueEntity.attributes.has_key('igdb_slug'),
                        CatalogueEntity.attributes['igdb_slug'].astext.in_(list(set(slugs))),
                    )
                )
            ).all()
            rows.extend(slug_rows)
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


def _base_active_game_clauses(*, include_expansions=False, include_identity_namespace=True):
    from core.game_release_bundles import active_edge as release_bundle_edge
    allowed_classes = sorted(LOCAL_INDEPENDENT | ({'expansion'} if include_expansions else set()))
    clauses = [
        CatalogueEntity.kind == 'game',
        func.coalesce(cast(CatalogueEntity.attributes['source_active'].astext, Boolean), True).is_(True),
        func.coalesce(cast(CatalogueEntity.attributes['igdb_deleted'].astext, Boolean), False).is_(False),
        func.coalesce(cast(CatalogueEntity.attributes['mobile_only'].astext, Boolean), False).is_(False),
        or_(
            ~CatalogueEntity.attributes.has_key('version_parent'),
            CatalogueEntity.attributes['version_parent'].astext.is_(None),
        ),
        func.coalesce(CatalogueEntity.attributes['game_class'].astext, 'game').in_(allowed_classes),
        ~select(CatalogueRelationship.id).where(
            CatalogueRelationship.source_id == CatalogueEntity.id,
            *release_bundle_edge(CatalogueRelationship),
        ).exists(),
    ]
    if include_identity_namespace:
        clauses.append(CatalogueIdentity.namespace == 'igdb.game')
    return clauses


def _primary_igdb_identity():
    """Select one canonical IGDB external_id per game entity so duplicate identities never double-emit cards."""
    return (
        select(CatalogueIdentity.external_id.label('external_id'))
        .where(
            CatalogueIdentity.entity_id == CatalogueEntity.id,
            CatalogueIdentity.namespace == 'igdb.game',
        )
        .order_by(
            (CatalogueIdentity.external_id == CatalogueEntity.attributes['igdb_id'].astext).desc().nullslast(),
            CatalogueIdentity.id.asc(),
        )
        .limit(1)
        .lateral()
    )


def build_game_text_branch_queries(term, *, is_broader=False):
    """Build the exact indexed SQLAlchemy branch queries used by local game text search."""
    q_clean = term.strip()
    q_tokens = [tok for tok in normalized(q_clean).split() if len(tok) >= 2]
    branches = []

    # Branch 1: Exact case-insensitive title match (uses ix_catalogue_game_lower_name).
    if not is_broader:
        branches.append((
            'exact',
            select(CatalogueEntity, CatalogueIdentity.external_id)
            .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
            .where(
                CatalogueEntity.kind == 'game',
                CatalogueIdentity.namespace == 'igdb.game',
                func.lower(CatalogueEntity.name) == q_clean.casefold(),
            )
            .limit(100),
        ))

    # Branch 2: Indexed trigram title match (uses ix_catalogue_game_name_trgm).
    trgm_patterns = []
    if len(q_clean) >= 2:
        trgm_patterns.append(q_clean)
    if len(q_tokens) > 1:
        longest = max(q_tokens, key=len)
        if longest not in trgm_patterns:
            trgm_patterns.append(longest)
        if q_tokens[0] not in trgm_patterns:
            trgm_patterns.append(q_tokens[0])
    elif q_tokens and q_tokens[0] not in trgm_patterns:
        trgm_patterns.append(q_tokens[0])

    rating_expr = func.coalesce(cast(CatalogueEntity.attributes['rating_count'].astext, Integer), 0)
    # Original and folded spellings frequently differ only by case. ILIKE and
    # the pair index already fold case, so those branches were identical.
    patterns = list(dict.fromkeys(value.lower() for value in trgm_patterns))

    def ranked_matches(condition, limit):
        # Sort narrow rows for common pairs. Only bound games count toward
        # the candidate budget, and only those games need full metadata.
        ranked = (select(CatalogueEntity.id, rating_expr.label('ratings'))
                  .where(CatalogueEntity.kind == 'game', condition)
                  .order_by(rating_expr.desc(), CatalogueEntity.id)
                  .subquery())
        selected = (select(ranked, CatalogueIdentity.external_id)
                    .join(CatalogueIdentity, CatalogueIdentity.entity_id == ranked.c.id)
                    .where(CatalogueIdentity.namespace == 'igdb.game')
                    .order_by(ranked.c.ratings.desc(), ranked.c.id, CatalogueIdentity.id)
                    .limit(limit).subquery())
        return (select(CatalogueEntity, selected.c.external_id)
                .join(selected, selected.c.id == CatalogueEntity.id)
                .order_by(selected.c.ratings.desc(), selected.c.id, selected.c.external_id))

    for idx, pat in enumerate(patterns[:2]):
        branches.append((f'trgm_{idx}', ranked_matches(title_substring(CatalogueEntity.name, pat), 400)))

    # Branch 3: Indexed partial alias trigram match (uses ix_catalogue_game_aliases_trgm).
    alias_expr = (
        func.coalesce(CatalogueEntity.attributes['former_names'].astext, '')
        + ' '
        + func.coalesce(CatalogueEntity.attributes['alternative_names'].astext, '')
    )
    has_alias = or_(
        CatalogueEntity.attributes.has_key('former_names'),
        CatalogueEntity.attributes.has_key('alternative_names'),
    )
    branches.append(('alias', ranked_matches(has_alias & title_substring(alias_expr, q_clean), 200)))
    return branches


async def _query_local_text_indexed(sessions, term, *, is_broader=False):
    """Run indexed branches against compact `catalogue_title_search` when migrated,
    falling back to `catalogue_entities` on bare unmigrated test fixtures."""
    from core.title_search_index import cts_available, fetch_game_text_fast

    async with sessions() as db:
        if await cts_available(db):
            results = await fetch_game_text_fast(db, term, is_broader=is_broader)
        else:
            branches = build_game_text_branch_queries(term, is_broader=is_broader)
            results = []
            seen_entities = set()
            for name, stmt in branches:
                if name.startswith('trgm_') and name != 'trgm_0' and len(results) >= 400:
                    continue
                for entity, ext_id in (await db.execute(stmt)).all():
                    if entity.id not in seen_entities:
                        seen_entities.add(entity.id)
                        results.append((entity, ext_id))

        # Verify expansion parents in one batch query.
        exp_entities = [e for e, _ in results if (e.attributes or {}).get('game_class') == 'expansion']
        verified_expansions = await _verified_expansion_entity_ids(db, exp_entities)

    return results, verified_expansions


async def rank_text_matches(db, matched, q_clean):
    # Steam can change the reveal tie-break only for sufficiently followed
    # titles without corroboration already in the local document.
    needs_steam = [entity.id for entity, _ in matched
                   if _reveal_signal(entity, has_steam=True) and not _reveal_signal(entity)]
    steam_entities = set(await db.scalars(select(CatalogueIdentity.entity_id).where(
        CatalogueIdentity.namespace == 'steam.app',
        CatalogueIdentity.entity_id.in_(needs_steam)))) if needs_steam else set()
    matched.sort(
        key=lambda pair: (
            0 if _is_exact_match(q_clean, pair[0]) else 1,
            -_best_rank(q_clean, pair[0]),
            -_reveal_signal(pair[0], has_steam=pair[0].id in steam_entities),
            -(pair[1].get('rating_count') or 0),
            -(pair[1].get('hypes') or 0),
            pair[1]['igdb_id'],
        )
    )


async def ranked_preview_cards(db, term, rows, *, query=None):
    from core import local_search_ram
    from core.game_browse import matches

    cache_key = None
    if query is None:
        cache_key = local_search_ram.make_key(
            db,
            'ranked_preview_cards',
            normalized(term),
            tuple(row.id for row in rows),
        )

    async def _build_cards():
        expansions = [row for row in rows if (row.attributes or {}).get('game_class') == 'expansion']
        verified = await _verified_expansion_entity_ids(db, expansions)
        matched = []
        for row in rows:
            card = entity_to_card(row, row.native, expansions=True, verified_expansions=verified)
            if card and (query is None or matches(card, query)):
                matched.append((row, card))
        await rank_text_matches(db, matched, term)
        return [card for _, card in matched]

    return await local_search_ram.get_or_build(cache_key, _build_cards)


async def browse_preview(db, query, limit):
    from core.quick_local import title_candidates

    rows = await title_candidates(db, query['q'], ('game',))
    cards = await ranked_preview_cards(db, query['q'], rows, query=query)
    return {'rows': cards[:limit]}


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
    _skip_cache=False,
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

    if not q and not _skip_cache:
        from core import local_search_ram
        browse_cache_key = local_search_ram.make_key(
            sessions,
            'game_browse',
            sort,
            int(offset),
            tuple(sorted(genres)),
            tuple(sorted(platforms)),
            start,
            end,
            cutoff,
            bool(ascending),
            rule,
        )
        if browse_cache_key is not None:
            async def _build_browse_payload():
                result = await local_catalogue_feed(
                    sessions, sort, offset=offset, genres=genres, platforms=platforms,
                    start=start, end=end, q=q, search_mode=search_mode,
                    ascending=ascending, released_before=released_before, policy=policy,
                    _skip_cache=True,
                )
                return result['data']

            payload_data = await local_search_ram.get_or_build(
                browse_cache_key,
                _build_browse_payload,
                is_empty_fn=lambda value: not value.get('rows'),
            )
            return {
                'data': payload_data,
                'stale': False,
                'error': None,
                'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            }

    mode = search_mode
    if q:
        from core import local_search_ram, ram_warmer

        q_clean = q.strip()
        cache_key = local_search_ram.make_key(
            sessions,
            'game_search',
            sort,
            int(offset),
            tuple(sorted(genres)),
            tuple(sorted(platforms)),
            start,
            end,
            cutoff,
            q_clean.casefold(),
            int(mode),
            bool(ascending),
        )
        if cache_key is not None:
            ram_warmer.record_touch('search_game', q_clean.casefold())

        async def _build_search_payload():
            search_mode_value = mode
            effective_q = broader_query(q_clean) if search_mode_value else q_clean
            candidates, verified_expansions = await _query_local_text_indexed(
                sessions, effective_q or q_clean, is_broader=bool(search_mode_value)
            )

            def _collect_text(raw_candidates, ver_exp, *, require_partial=False):
                out = []
                seen_ids = set()
                for entity, ext_id in raw_candidates:
                    if not ext_id.isdigit():
                        continue
                    igdb_id = int(ext_id)
                    if igdb_id in seen_ids:
                        continue
                    value = entity_to_card(entity, igdb_id, expansions=True, verified_expansions=ver_exp)
                    if not value:
                        continue
                    if require_partial:
                        if not any(matches_partial(q_clean, name) for name in _searchable_names(entity)):
                            continue
                    elif not _matches_query(q_clean, entity):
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

            matched = _collect_text(candidates, verified_expansions, require_partial=bool(search_mode_value))
            if offset == 0 and not search_mode_value and not matched and (broader := broader_query(q_clean)):
                search_mode_value = 1
                b_candidates, b_ver_exp = await _query_local_text_indexed(sessions, broader, is_broader=True)
                matched = _collect_text(b_candidates, b_ver_exp, require_partial=True)

            if matched:
                async with sessions() as db:
                    await rank_text_matches(db, matched, q_clean)
            page_slice = matched[offset:offset + 100]
            rows = [{**value, 'source_rank': offset + idx + 1} for idx, (_, value) in enumerate(page_slice)]
            has_more = len(matched) > offset + len(page_slice)
            return {
                'rows': rows,
                'has_more': has_more,
                'next_offset': offset + len(page_slice),
                'search_mode': search_mode_value,
                'source': 'Local IGDB search',
            }

        payload_data = await local_search_ram.get_or_build(
            cache_key, _build_search_payload,
            is_empty_fn=lambda value: not value.get('rows'),
        )
        return {
            'data': payload_data,
            'stale': False,
            'error': None,
            'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        }

    # Non-search Browse: push ALL filters into SQL BEFORE ordering & pagination so
    # future/other-genre/other-platform rows never crowd out eligible results.
    rating_expr = func.coalesce(cast(CatalogueEntity.attributes['rating_count'].astext, Integer), 0)
    hypes_expr = func.coalesce(cast(CatalogueEntity.attributes['hypes'].astext, Integer), 0)
    score_expr = func.coalesce(cast(CatalogueEntity.attributes['total_rating'].astext, Float), 0.0)
    rel_expr = CatalogueEntity.attributes['release_date'].astext

    clauses = _base_active_game_clauses(include_expansions=False, include_identity_namespace=False)
    if sort == 'popular':
        clauses.append(rating_expr > 0)
    if rule.get('ratings') or rule.get('follows'):
        eng = []
        if rule.get('ratings'):
            eng.append(rating_expr >= int(rule['ratings']))
        if rule.get('follows'):
            eng.append(hypes_expr >= int(rule['follows']))
        clauses.append(or_(*eng))
    if rule.get('score'):
        clauses.append(score_expr >= float(rule['score']))
    if genres:
        clauses.append(
            text(
                "jsonb_path_query_array(COALESCE(catalogue_entities.attributes->'genre_filters', '{}'::jsonb), '$.*') "
                "?| :genre_vals"
            ).bindparams(bindparam('genre_vals', sorted(genre_set), type_=ARRAY(String)))
        )
    if platforms:
        plat_ids = sorted(set(platforms))
        if len(plat_ids) <= 20:
            clauses.append(
                or_(
                    *(CatalogueEntity.attributes['platforms'].contains([{'id': str(p)}]) for p in plat_ids),
                    *(CatalogueEntity.attributes['platforms'].contains([{'id': int(p)}]) for p in plat_ids),
                )
            )
        else:
            clauses.append(
                text(
                    "EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(catalogue_entities.attributes->'platforms', '[]'::jsonb)) pl "
                    "WHERE (pl->>'id') = ANY(:plat_vals))"
                ).bindparams(plat_vals=[str(p) for p in plat_ids])
            )
    if cutoff:
        clauses.append(rel_expr.is_not(None))
        clauses.append(rel_expr <= cutoff)
    if first:
        clauses.append(rel_expr.is_not(None))
        # Conservative year floor so year-precision dates overlapping `first` survive SQL,
        # while earlier years are filtered out before LIMIT/OFFSET.
        clauses.append(rel_expr >= f'{first.year:04d}')
    if last:
        clauses.append(rel_expr.is_not(None))
        clauses.append(rel_expr < f'{last.year + 1:04d}')

    primary_igdb = _primary_igdb_identity()
    stmt = (
        select(CatalogueEntity, primary_igdb.c.external_id)
        .join(primary_igdb, text('true'))
        .where(*clauses)
    )
    if sort == 'popular':
        stmt = stmt.order_by(rating_expr.desc(), hypes_expr.desc(), CatalogueEntity.id.asc())
    elif ascending:
        stmt = stmt.order_by(rel_expr.asc().nullslast(), CatalogueEntity.id.asc())
    else:
        stmt = stmt.order_by(rel_expr.desc().nullslast(), CatalogueEntity.id.asc())

    # Fetch bounded filtered window from SQL at `offset` (150 rows -> up to 100 returned + lookahead).
    stmt = stmt.offset(offset).limit(150)
    async with sessions() as db:
        raw_rows = (await db.execute(stmt)).all()

    rows, seen, seen_entities = [], set(), set()
    consumed = 0
    for entity, ext_id in raw_rows:
        consumed += 1
        if not ext_id.isdigit() or entity.id in seen_entities:
            continue
        igdb_id = int(ext_id)
        if igdb_id in seen:
            continue
        value = entity_to_card(entity, igdb_id, expansions=False)
        if not value:
            continue
        if not accepts(value, rule):
            continue
        if genre_set and not genre_set.intersection(g['id'] for g in value['genres']):
            continue
        if platform_set and not platform_set.intersection(value['platform_ids']):
            continue
        if not in_range(value, start, end, released_before=cutoff):
            continue
        seen_entities.add(entity.id)
        seen.add(igdb_id)
        rows.append({**value, 'canonical_id': entity.id, 'source_rank': offset + consumed})
        if len(rows) == 100:
            break

    has_more = len(raw_rows) == 150 or consumed < len(raw_rows)
    browse_data = {
        'rows': rows,
        'has_more': has_more,
        'next_offset': offset + consumed,
        'search_mode': 0,
        'source': 'Local IGDB catalogue',
    }
    return {
        'data': browse_data,
        'stale': False,
        'error': None,
        'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }


async def local_attention(sessions, *, sellers=False, offset=0):
    """Serve Trending (local IGDB attention) or Top sellers (verified sales ranking only)."""
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10000:
        raise ProviderError('invalid_request')

    if sellers:
        # Never mislabel hype-sorted unreleased games as Steam Top Sellers.
        # Use cached Steam Global Top Sellers ranking if available, or explicit local sales ranks.
        from core.game_browse_sources import GameBrowseSources, card
        chart = select(MetadataSnapshot.payload).where(
            MetadataSnapshot.provider == 'igdb',
            MetadataSnapshot.kind == 'game_browse_ranks',
            MetadataSnapshot.payload['source'].astext == 'Steam Global Top Sellers',
        ).order_by(MetadataSnapshot.fetched_at.desc()).limit(1)
        segment = MetadataSnapshot.payload['offset'].as_integer()
        async with sessions() as db:
            cached = await db.scalar(chart.where(segment == offset))
            positions = cached.get('rows') if isinstance(cached, dict) else None
            if positions:
                observed = cached.get('source_at')
                GameBrowseSources.require_source_time(observed, 3 * 86400)
                following = offset + len(positions)
                # The mirror publishes a bounded chart. Never promise a page
                # beyond the last verified segment from this observation.
                more = False
                if cached.get('has_more'):
                    next_segment = await db.scalar(chart.where(segment == following))
                    more = bool(next_segment and next_segment.get('rows')
                                and next_segment.get('source_at') == observed)
        if positions:
            hydrated = await local_games(sessions, identifiers=[r['game_id'] for r in positions if _positive(r.get('game_id'))])
            by_id = {row['id']: card(row) for row in hydrated}
            rows, seen = [], set()
            for idx, pos in enumerate(positions, start=offset + 1):
                val = by_id.get(pos.get('game_id'))
                if val and val['igdb_id'] not in seen:
                    seen.add(val['igdb_id'])
                    rows.append({**val, 'source_rank': idx})
            return {
                'data': {
                    'rows': rows,
                    'source': 'Steam Global Top Sellers (cached)',
                    'source_at': observed,
                    'has_more': more,
                    'coverage_limited': bool(cached.get('has_more')) and not more,
                    'next_offset': following,
                },
                'stale': False,
                'error': None,
                'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            }
        # Check explicit local steam_top_seller_rank evidence if mirrored.
        rank_expr = cast(CatalogueEntity.attributes['steam_top_seller_rank'].astext, Integer)
        primary_igdb = _primary_igdb_identity()
        stmt = (
            select(CatalogueEntity, primary_igdb.c.external_id)
            .join(primary_igdb, text('true'))
            .where(
                *_base_active_game_clauses(include_expansions=False, include_identity_namespace=False),
                CatalogueEntity.attributes.has_key('steam_top_seller_rank'),
            )
            .order_by(rank_expr.asc(), CatalogueEntity.id.asc())
            .offset(offset)
            .limit(101)
        )
        async with sessions() as db:
            seller_rows = (await db.execute(stmt)).all()
        if not seller_rows:
            raise ProviderError('unavailable')
        cards, seen, seen_entities = [], set(), set()
        for entity, ext_id in seller_rows[:100]:
            if ext_id.isdigit() and entity.id not in seen_entities and int(ext_id) not in seen:
                val = entity_to_card(entity, int(ext_id))
                if val:
                    seen_entities.add(entity.id)
                    seen.add(val['igdb_id'])
                    cards.append({**val, 'canonical_id': entity.id, 'source_rank': offset + len(cards) + 1})
        observed = int(datetime.now(timezone.utc).timestamp())
        return {
            'data': {
                'rows': cards,
                'source': 'Local Steam Top Sellers',
                'source_at': observed,
                'has_more': len(seller_rows) > 100,
                'next_offset': offset + len(cards),
            },
            'stale': False,
            'error': None,
            'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        }

    hypes_expr = func.coalesce(cast(CatalogueEntity.attributes['hypes'].astext, Integer), 0)
    rating_expr = func.coalesce(cast(CatalogueEntity.attributes['rating_count'].astext, Integer), 0)
    primary_igdb = _primary_igdb_identity()
    stmt = (
        select(CatalogueEntity, primary_igdb.c.external_id)
        .join(primary_igdb, text('true'))
        .where(*_base_active_game_clauses(include_expansions=False, include_identity_namespace=False))
        .order_by(hypes_expr.desc(), rating_expr.desc(), CatalogueEntity.id.asc())
        .offset(offset)
        .limit(120)
    )
    async with sessions() as db:
        candidates = (await db.execute(stmt)).all()
    cards = []
    seen = set()
    seen_entities = set()
    consumed = 0
    for entity, ext_id in candidates:
        consumed += 1
        if not ext_id.isdigit() or entity.id in seen_entities:
            continue
        igdb_id = int(ext_id)
        if igdb_id in seen:
            continue
        value = entity_to_card(entity, igdb_id)
        if value:
            seen_entities.add(entity.id)
            seen.add(igdb_id)
            cards.append({**value, 'canonical_id': entity.id, 'source_rank': offset + consumed})
            if len(cards) == 100:
                break
    observed = int(datetime.now(timezone.utc).timestamp())
    return {
        'data': {
            'rows': cards,
            'source': 'Local IGDB attention',
            'source_at': observed,
            'has_more': len(candidates) == 120 or consumed < len(candidates),
            'next_offset': offset + consumed,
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
            'rating_count': card.get('rating_count'),
            'hypes': card.get('hypes'),
            'total_rating': card.get('total_rating'),
        })
    return results


def game_keyset_scope(query: dict, limit: int) -> str:
    from core.browse_deep_paging import deep_scope
    return deep_scope('gk', {
        'category': query.get('category'),
        'genres': sorted(query.get('genres') or ()),
        'platforms': sorted(query.get('platforms') or ()),
        'start': query.get('start'),
        'end': query.get('end'),
        'released_before': query.get('released_before'),
        'ascending': bool(query.get('ascending')),
        'hide_erotic_games': bool(query.get('hide_erotic_games', True)),
        'policy': query.get('policy') or {},
        'limit': int(limit),
    })


def game_keyset_values(category: str, row: dict) -> list:
    if category == 'popular':
        return [int(row.get('rating_count') or 0), int(row.get('hypes') or 0)]
    if category == 'trending':
        return [int(row.get('hypes') or 0), int(row.get('rating_count') or 0)]
    if category == 'newest':
        return [row.get('release_date') or None]
    if category == 'score':
        return [float(row.get('total_rating') or 0.0), int(row.get('rating_count') or 0)]
    return []


def game_keyset_cursor_from_row(query: dict, limit: int, row: dict) -> str | None:
    from core.browse_deep_paging import encode_deep_cursor
    category = query.get('category')
    entity_id = row.get('canonical_id')
    if category not in {'trending', 'popular', 'newest', 'score'} or not isinstance(entity_id, int) or entity_id <= 0:
        return None
    scope = game_keyset_scope(query, limit)
    return encode_deep_cursor('gk', scope, game_keyset_values(category, row), entity_id)


async def local_keyset_browse(db, query: dict, *, limit: int = 24, cursor: str | None = None) -> dict:
    """True infinite-scroll keyset pagination over local IGDB catalogue_entities.

    Uses existing composite partial B-tree indexes (mt153_game_browse_indexes)
    for O(log N) paging at any depth, backed by `local_search_ram` singleflight
    and bounded compressed LRU so concurrent viewers share public pages.
    """
    from core.browse_deep_paging import (
        DeepCursorExpired,
        DeepCursorInvalid,
        cached_deep_page,
        decode_deep_cursor,
        encode_deep_cursor,
        keyset_predicate,
    )

    category = query.get('category')
    if category not in {'trending', 'popular', 'newest', 'score'} or not 1 <= limit <= 48:
        raise ProviderError('invalid_request')

    scope = game_keyset_scope(query, limit)
    after_values = None
    after_id = None
    if cursor:
        try:
            decoded = decode_deep_cursor(cursor, 'gk', scope)
        except DeepCursorExpired:
            raise ProviderError('cursor_expired') from None
        except DeepCursorInvalid:
            raise ProviderError('invalid_cursor') from None
        if decoded is None:
            raise ProviderError('invalid_cursor')
        after_values, after_id = decoded

    async def _build() -> dict:
        rating_expr = func.coalesce(cast(CatalogueEntity.attributes['rating_count'].astext, Integer), 0)
        hypes_expr = func.coalesce(cast(CatalogueEntity.attributes['hypes'].astext, Integer), 0)
        score_expr = func.coalesce(cast(CatalogueEntity.attributes['total_rating'].astext, Float), 0.0)
        rel_expr = CatalogueEntity.attributes['release_date'].astext

        rule = query.get('policy') or {}
        ascending = bool(query.get('ascending'))
        cutoff = query.get('released_before')
        start = query.get('start')
        end = query.get('end')
        genre_set = set(query.get('genres') or ())
        platform_set = {f'igdb.platform:{p}' for p in (query.get('platforms') or ())}

        clauses = _base_active_game_clauses(include_expansions=False, include_identity_namespace=False)
        if category == 'popular':
            clauses.append(rating_expr > 0)
        elif category == 'score':
            clauses.append(score_expr > 0)
        elif category == 'newest':
            clauses.append(rel_expr.is_not(None))
        if rule.get('ratings') or rule.get('follows'):
            eng = []
            if rule.get('ratings'):
                eng.append(rating_expr >= int(rule['ratings']))
            if rule.get('follows'):
                eng.append(hypes_expr >= int(rule['follows']))
            clauses.append(or_(*eng))
        if rule.get('score'):
            clauses.append(score_expr >= float(rule['score']))
        if genre_set:
            clauses.append(
                text(
                    "jsonb_path_query_array(COALESCE(catalogue_entities.attributes->'genre_filters', '{}'::jsonb), '$.*') "
                    "?| :genre_vals"
                ).bindparams(bindparam('genre_vals', sorted(genre_set), type_=ARRAY(String)))
            )
        if query.get('platforms'):
            plat_ids = sorted(set(query['platforms']))
            clauses.append(
                text(
                    "EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(catalogue_entities.attributes->'platforms', '[]'::jsonb)) pl "
                    "WHERE (pl->>'id') = ANY(:plat_vals))"
                ).bindparams(plat_vals=[str(p) for p in plat_ids])
            )
        if cutoff:
            clauses.append(rel_expr.is_not(None))
            clauses.append(rel_expr <= cutoff)
        if start:
            clauses.append(rel_expr.is_not(None))
            clauses.append(rel_expr >= str(start)[:4])
        if end:
            clauses.append(rel_expr.is_not(None))
            clauses.append(rel_expr <= f'{str(end)[:4]}-12-31')

        if after_values is not None and after_id is not None:
            if category == 'popular' and len(after_values) == 2:
                specs = [(rating_expr, int(after_values[0]), 'desc'), (hypes_expr, int(after_values[1]), 'desc'), (CatalogueEntity.id, after_id, 'asc')]
            elif category == 'trending' and len(after_values) == 2:
                specs = [(hypes_expr, int(after_values[0]), 'desc'), (rating_expr, int(after_values[1]), 'desc'), (CatalogueEntity.id, after_id, 'asc')]
            elif category == 'newest' and len(after_values) == 1:
                specs = [(rel_expr, after_values[0], 'asc' if ascending else 'desc'), (CatalogueEntity.id, after_id, 'asc')]
            elif category == 'score' and len(after_values) == 2:
                specs = [(score_expr, float(after_values[0]), 'desc'), (rating_expr, int(after_values[1]), 'desc'), (CatalogueEntity.id, after_id, 'asc')]
            else:
                raise ProviderError('invalid_cursor')
            pred = keyset_predicate(specs)
            if pred is not None:
                clauses.append(pred)

        primary_igdb = _primary_igdb_identity()
        stmt = (
            select(CatalogueEntity, primary_igdb.c.external_id)
            .join(primary_igdb, text('true'))
            .where(*clauses)
        )
        if category == 'popular':
            stmt = stmt.order_by(rating_expr.desc(), hypes_expr.desc(), CatalogueEntity.id.asc())
        elif category == 'trending':
            stmt = stmt.order_by(hypes_expr.desc(), rating_expr.desc(), CatalogueEntity.id.asc())
        elif category == 'score':
            stmt = stmt.order_by(score_expr.desc(), rating_expr.desc(), CatalogueEntity.id.asc())
        elif ascending:
            stmt = stmt.order_by(rel_expr.asc().nullslast(), CatalogueEntity.id.asc())
        else:
            stmt = stmt.order_by(rel_expr.desc().nullslast(), CatalogueEntity.id.asc())

        fetch_size = max(limit * 3, 72)
        raw_rows = (await db.execute(stmt.limit(fetch_size + 1))).all()
        rows: list[dict] = []
        seen_igdb: set[int] = set()
        seen_entities: set[int] = set()
        last_key_row: dict | None = None
        consumed = 0
        for entity, ext_id in raw_rows[:fetch_size]:
            consumed += 1
            if not ext_id or not str(ext_id).isdigit() or entity.id in seen_entities:
                continue
            igdb_id = int(ext_id)
            if igdb_id in seen_igdb:
                continue
            value = entity_to_card(entity, igdb_id, expansions=False)
            if not value:
                continue
            if query.get('hide_erotic_games', True) and value.get('is_erotic'):
                continue
            if not accepts(value, rule):
                continue
            if genre_set and not genre_set.intersection(g['id'] for g in value['genres']):
                continue
            if platform_set and not platform_set.intersection(value['platform_ids']):
                continue
            if not in_range(value, start, end, released_before=cutoff):
                continue
            seen_entities.add(entity.id)
            seen_igdb.add(igdb_id)
            row = {**value, 'canonical_id': entity.id}
            rows.append(row)
            last_key_row = row
            if len(rows) >= limit:
                break

        has_more = (len(raw_rows) > fetch_size or consumed < min(len(raw_rows), fetch_size)) and last_key_row is not None
        next_cursor = (
            encode_deep_cursor('gk', scope, game_keyset_values(category, last_key_row), last_key_row['canonical_id'])
            if has_more and last_key_row is not None
            else None
        )
        return {
            'rows': rows,
            'has_more': has_more,
            'cursor': next_cursor,
            'partial': False,
            'coverage_limited': False,
            'stale': False,
            'source': 'Local IGDB catalogue',
            'source_at': int(datetime.now(timezone.utc).timestamp()),
            'fetched_at': datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            'prepared': False,
        }

    return await cached_deep_page(db, 'game_deep_keyset', (scope, after_values, after_id), _build)

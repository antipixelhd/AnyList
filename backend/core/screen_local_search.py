"""Local PostgreSQL screen search projection & parity helpers (3.4.5).

Projects TMDB popularity, vote_count, original_title/original_name, and TheTVDB
aliases from already-stored MetadataSnapshot payloads onto CatalogueEntity so
local screen search matches live provider search on native, localized, and
alternate titles with zero provider calls.
"""
from sqlalchemy import Float, Integer, String, cast, func, or_, select, text

from core.catalog_search import matches_result_filters, search_rank
from core.game_search import normalized
from core.result_categories import default_excluded_categories
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot

TIER1_MIN_POPULARITY = 1.0
TIER1_MIN_VOTES = 250


def screen_searchable_names(entity) -> list[str]:
    attrs = entity.attributes or {}
    names = [entity.name]
    for field in ('original_title', 'original_name'):
        val = attrs.get(field)
        if isinstance(val, str) and val and val not in names:
            names.append(val)
    for alias in attrs.get('aliases') or ():
        if isinstance(alias, str) and alias:
            names.append(alias)
        elif isinstance(alias, dict) and isinstance(alias.get('name'), str) and alias['name']:
            names.append(alias['name'])
    return names


async def project_screen_search_attributes(db, *, limit: int = 5000) -> int:
    """Project popularity, vote_count, original_title/name, and TVDB aliases from stored snapshots."""
    res = await db.execute(
        text(
            """
            WITH candidates AS (
                SELECT e.id,
                       COALESCE(
                           NULLIF(t.payload->>'original_title', ''),
                           NULLIF(t.payload->>'original_name', '')
                       ) AS orig_title,
                       (t.payload->>'popularity')::double precision AS pop,
                       (t.payload->>'vote_count')::integer AS votes,
                       (
                           SELECT jsonb_agg(DISTINCT a->>'name')
                           FROM catalogue_metadata_snapshots v,
                                jsonb_array_elements(
                                    CASE WHEN jsonb_typeof(v.payload->'aliases') = 'array'
                                         THEN v.payload->'aliases'
                                         ELSE '[]'::jsonb
                                    END
                                ) a
                           WHERE v.entity_id = e.id
                             AND v.provider = 'tvdb'
                             AND v.kind = e.kind
                             AND NULLIF(a->>'name', '') IS NOT NULL
                       ) AS tvdb_aliases
                FROM catalogue_entities e
                JOIN catalogue_metadata_snapshots t
                  ON t.entity_id = e.id
                 AND t.provider = 'tmdb'
                 AND t.kind = e.kind
                WHERE e.kind IN ('movie', 'series')
                  AND (NOT (e.attributes ? 'popularity') OR NOT (e.attributes ? 'original_title'))
                LIMIT :limit
            )
            UPDATE catalogue_entities e
            SET attributes = e.attributes
                || CASE WHEN c.pop IS NOT NULL THEN jsonb_build_object('popularity', c.pop) ELSE '{}'::jsonb END
                || CASE WHEN c.votes IS NOT NULL THEN jsonb_build_object('vote_count', c.votes) ELSE '{}'::jsonb END
                || CASE WHEN c.orig_title IS NOT NULL THEN jsonb_build_object('original_title', c.orig_title) ELSE '{}'::jsonb END
                || CASE WHEN c.tvdb_aliases IS NOT NULL THEN jsonb_build_object('aliases', c.tvdb_aliases) ELSE '{}'::jsonb END
            FROM candidates c
            WHERE e.id = c.id
            """
        ),
        {'limit': limit},
    )
    return res.rowcount or 0


async def search_local_screen_catalogue(
    db,
    query: str,
    *,
    media_type: str | None = None,
    limit: int = 24,
    min_runtime: int = 0,
    excluded_genres: list[int] | None = None,
    tier1_only: bool = True,
) -> list[dict]:
    """Search local CatalogueEntity(movie/series) using title, original_title, and TVDB aliases."""
    q = (query or '').strip()
    if len(q) < 2:
        return []
    kinds = [media_type] if media_type in ('movie', 'series') else ['movie', 'series']
    excluded = default_excluded_categories() if excluded_genres is None else excluded_genres
    orig_expr = func.coalesce(
        CatalogueEntity.attributes['original_title'].astext,
        CatalogueEntity.attributes['original_name'].astext,
    )
    alias_expr = cast(CatalogueEntity.attributes['aliases'], String)
    pop_expr = func.coalesce(cast(CatalogueEntity.attributes['popularity'].astext, Float), 0.0)
    votes_expr = func.coalesce(cast(CatalogueEntity.attributes['vote_count'].astext, Integer), 0)

    stmt = (
        select(CatalogueEntity, CatalogueIdentity.namespace, CatalogueIdentity.external_id)
        .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
        .where(
            CatalogueEntity.kind.in_(kinds),
            CatalogueIdentity.namespace.in_(('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series')),
            or_(
                CatalogueEntity.name.ilike(f'%{q}%'),
                orig_expr.ilike(f'%{q}%'),
                alias_expr.ilike(f'%{q}%'),
            ),
        )
    )
    if tier1_only:
        stmt = stmt.where(
            or_(
                pop_expr >= TIER1_MIN_POPULARITY,
                votes_expr >= TIER1_MIN_VOTES,
                # Keep exact title/alias matches even below tier-1 threshold.
                func.lower(CatalogueEntity.name) == q.casefold(),
                func.lower(orig_expr) == q.casefold(),
            )
        )
    stmt = stmt.order_by(pop_expr.desc(), votes_expr.desc(), CatalogueEntity.id.asc()).limit(250)
    rows = (await db.execute(stmt)).all()

    by_entity = {}
    for entity, ns, ext_id in rows:
        entry = by_entity.setdefault(entity.id, {'entity': entity, 'ids': {}})
        entry['ids'][ns] = ext_id

    results = []
    q_norm = normalized(q)
    for entry in by_entity.values():
        entity = entry['entity']
        attrs = entity.attributes or {}
        if attrs.get('adult') is True or attrs.get('source_active') is False:
            continue
        item_meta = {
            'genres': attrs.get('genres') or [],
            'genre_ids': attrs.get('genre_ids') or [],
            'runtime': attrs.get('runtime'),
        }
        if not matches_result_filters(item_meta, entity.kind, min_runtime=min_runtime, excluded_genres=excluded):
            continue
        names = screen_searchable_names(entity)
        best_rank = max((search_rank(q_norm, {'name': normalized(n)}) for n in names), default=0)
        exact = any(normalized(n) == q_norm for n in names)
        tmdb_ns = f'tmdb.{entity.kind}'
        tvdb_ns = f'tvdb.{entity.kind}'
        results.append({
            'entity_id': entity.id,
            'media_type': entity.kind,
            'title': entity.name,
            'original_title': attrs.get('original_title') or attrs.get('original_name'),
            'tmdb_id': int(entry['ids'][tmdb_ns]) if tmdb_ns in entry['ids'] and entry['ids'][tmdb_ns].isdigit() else None,
            'tvdb_id': int(entry['ids'][tvdb_ns]) if tvdb_ns in entry['ids'] and entry['ids'][tvdb_ns].isdigit() else None,
            'poster': entity.image_url,
            'release_date': attrs.get('release_date') or attrs.get('first_air_date'),
            'popularity': float(attrs.get('popularity') or 0.0),
            'vote_count': int(attrs.get('vote_count') or 0),
            '_exact': exact,
            '_rank': best_rank,
        })

    results.sort(key=lambda r: (0 if r['_exact'] else 1, -r['_rank'], -r['popularity'], -r['vote_count'], r['entity_id']))
    for r in results:
        r.pop('_exact', None)
        r.pop('_rank', None)
    return results[:limit]

"""Local PostgreSQL screen search projection & parity helpers (3.4.5).

Projects TMDB popularity, vote_count, runtime, original_language, origin/production
countries, original_title/original_name, and TheTVDB aliases from already-stored
MetadataSnapshot payloads onto CatalogueEntity so local screen search matches live
provider search on native, localized, and alternate titles with zero provider calls,
full anime-visibility parity, exact pagination, and zero sequential scans.
"""
from sqlalchemy import Float, func, or_, select, text

from core.catalog_search import matches_result_filters, search_rank
from core.game_search import normalized
from core.result_categories import default_excluded_categories
from models.catalogue import CatalogueEntity, CatalogueIdentity

TIER1_MIN_POPULARITY = 1.0
TIER1_MIN_VOTES = 250
# Fixed, page-independent candidate window guarantees deterministic ordering across pages.
FIXED_CANDIDATE_WINDOW = 500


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


def _normalize_origin_countries(attrs: dict) -> list[str]:
    codes = []
    seen = set()
    for field in ('origin_country', 'origin_countries', 'countries'):
        for val in attrs.get(field) or ():
            code = val.get('iso_3166_1') if isinstance(val, dict) else val
            if isinstance(code, str) and code.strip():
                upper = code.strip().upper()
                if upper not in seen:
                    seen.add(upper)
                    codes.append(upper)
    return codes


def _normalize_production_countries(attrs: dict) -> list[dict]:
    result = []
    seen = set()
    for val in attrs.get('production_countries') or ():
        code = val.get('iso_3166_1') if isinstance(val, dict) else val
        if isinstance(code, str) and code.strip():
            upper = code.strip().upper()
            if upper not in seen:
                seen.add(upper)
                result.append({'iso_3166_1': upper})
    return result


async def project_screen_search_attributes(db, *, limit: int = 5000) -> int:
    """Project popularity, vote_count, runtime, language, countries, original_title, and TVDB aliases."""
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
                       (t.payload->>'runtime')::integer AS runtime,
                       NULLIF(t.payload->>'original_language', '') AS orig_lang,
                       CASE WHEN jsonb_typeof(t.payload->'origin_country') = 'array'
                            THEN t.payload->'origin_country'
                            ELSE NULL
                       END AS origin_countries,
                       (
                           SELECT jsonb_agg(DISTINCT upper(c->>'iso_3166_1'))
                           FROM jsonb_array_elements(
                               CASE WHEN jsonb_typeof(t.payload->'production_countries') = 'array'
                                    THEN t.payload->'production_countries'
                                    ELSE '[]'::jsonb
                               END
                           ) c
                           WHERE NULLIF(c->>'iso_3166_1', '') IS NOT NULL
                       ) AS prod_countries,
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
                || CASE WHEN c.runtime IS NOT NULL AND c.runtime > 0 THEN jsonb_build_object('runtime', c.runtime) ELSE '{}'::jsonb END
                || CASE WHEN c.orig_lang IS NOT NULL THEN jsonb_build_object('original_language', c.orig_lang) ELSE '{}'::jsonb END
                || CASE WHEN c.origin_countries IS NOT NULL THEN jsonb_build_object('origin_countries', c.origin_countries) ELSE '{}'::jsonb END
                || CASE WHEN c.prod_countries IS NOT NULL THEN jsonb_build_object('production_countries', c.prod_countries) ELSE '{}'::jsonb END
                || CASE WHEN c.orig_title IS NOT NULL THEN jsonb_build_object('original_title', c.orig_title) ELSE '{}'::jsonb END
                || CASE WHEN c.tvdb_aliases IS NOT NULL THEN jsonb_build_object('aliases', c.tvdb_aliases) ELSE '{}'::jsonb END
            FROM candidates c
            WHERE e.id = c.id
            """
        ),
        {'limit': limit},
    )
    return res.rowcount or 0


async def _fetch_screen_candidates_indexed(db, q: str, kinds: list[str], *, branch_limit: int = 200):
    """Run separate indexed branches (exact lower name, exact lower original_title,
    pg_trgm name, pg_trgm original_title, partial pg_trgm aliases) so PostgreSQL
    never degrades to a sequential scan and exact matches/aliases are never crowded out."""
    q_lower = q.casefold()
    pat = f'%{q}%'
    orig_expr = func.coalesce(
        CatalogueEntity.attributes['original_title'].astext,
        CatalogueEntity.attributes['original_name'].astext,
    )
    pop_expr = func.coalesce(CatalogueEntity.attributes['popularity'].astext.cast(Float), 0.0)
    entities_by_id = {}
    saturated = False

    def _collect(rows, limit_used):
        nonlocal saturated
        if len(rows) >= limit_used:
            saturated = True
        for ent in rows:
            entities_by_id.setdefault(ent.id, ent)

    exact_limit = max(50, branch_limit // 2)
    orig_limit = max(100, branch_limit // 2)
    alias_limit = max(100, branch_limit // 2)

    # Branch 1: Exact case-insensitive title (ix_catalogue_screen_lower_name)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(CatalogueEntity.kind.in_(kinds), func.lower(CatalogueEntity.name) == q_lower)
                .limit(exact_limit)
            )
        ).all(),
        exact_limit,
    )

    # Branch 2: Exact case-insensitive original title (ix_catalogue_screen_lower_orig)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(
                    CatalogueEntity.kind.in_(kinds),
                    or_(
                        CatalogueEntity.attributes.has_key('original_title'),
                        CatalogueEntity.attributes.has_key('original_name'),
                    ),
                    func.lower(orig_expr) == q_lower,
                )
                .limit(exact_limit)
            )
        ).all(),
        exact_limit,
    )

    # Branch 3: Indexed trigram title match (ix_catalogue_screen_name_trgm)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(CatalogueEntity.kind.in_(kinds), CatalogueEntity.name.ilike(pat))
                .order_by(pop_expr.desc(), CatalogueEntity.id.asc())
                .limit(branch_limit)
            )
        ).all(),
        branch_limit,
    )

    # Branch 4: Indexed trigram original title match (ix_catalogue_screen_orig_trgm)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(
                    CatalogueEntity.kind.in_(kinds),
                    or_(
                        CatalogueEntity.attributes.has_key('original_title'),
                        CatalogueEntity.attributes.has_key('original_name'),
                    ),
                    orig_expr.ilike(pat),
                )
                .order_by(pop_expr.desc(), CatalogueEntity.id.asc())
                .limit(orig_limit)
            )
        ).all(),
        orig_limit,
    )

    # Branch 5: Indexed partial trigram TVDB alias match (ix_catalogue_screen_aliases_trgm)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(
                    CatalogueEntity.kind.in_(kinds),
                    CatalogueEntity.attributes.has_key('aliases'),
                    CatalogueEntity.attributes['aliases'].astext.ilike(pat),
                )
                .limit(alias_limit)
            )
        ).all(),
        alias_limit,
    )

    if not entities_by_id:
        return [], saturated

    id_rows = (
        await db.execute(
            select(CatalogueIdentity.entity_id, CatalogueIdentity.namespace, CatalogueIdentity.external_id).where(
                CatalogueIdentity.entity_id.in_(list(entities_by_id)),
                CatalogueIdentity.namespace.in_(('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series')),
            )
        )
    ).all()
    ids_by_entity = {}
    for eid, ns, ext_id in id_rows:
        ids_by_entity.setdefault(eid, {})[ns] = ext_id

    return [(ent, ids_by_entity.get(eid, {})) for eid, ent in entities_by_id.items() if eid in ids_by_entity], saturated


async def _ranked_screen_catalogue(
    db,
    query: str,
    *,
    media_type: str | None = None,
    limit: int = 24,
    min_runtime: int = 0,
    excluded_genres: list[int] | None = None,
    tier1_only: bool = True,
) -> tuple[list[dict], bool]:
    q = (query or '').strip()
    if len(q) < 2:
        return [], False
    kinds = [media_type] if media_type in ('movie', 'series') else ['movie', 'series']
    excluded = default_excluded_categories() if excluded_genres is None else excluded_genres

    branch_limit = FIXED_CANDIDATE_WINDOW if limit == FIXED_CANDIDATE_WINDOW else min(max(200, limit + 100), 1000)
    candidates, saturated = await _fetch_screen_candidates_indexed(db, q, kinds, branch_limit=branch_limit)

    results = []
    q_norm = normalized(q)
    for entity, ids in candidates:
        attrs = entity.attributes or {}
        if attrs.get('adult') is True or attrs.get('source_active') is False:
            continue
        names = screen_searchable_names(entity)
        exact = any(normalized(n) == q_norm for n in names)
        pop = float(attrs.get('popularity') or 0.0)
        votes = int(attrs.get('vote_count') or 0)
        # Exempt exact matches across canonical title, original_title, AND aliases from tier-1 floor.
        if tier1_only and not exact and pop < TIER1_MIN_POPULARITY and votes < TIER1_MIN_VOTES:
            continue
        item_meta = {
            'genres': attrs.get('genres') or [],
            'genre_ids': attrs.get('genre_ids') or [],
            'runtime': attrs.get('runtime'),
        }
        if not matches_result_filters(item_meta, entity.kind, min_runtime=min_runtime, excluded_genres=excluded):
            continue
        best_rank = max((search_rank(q_norm, {'name': normalized(n)}) for n in names), default=0)
        tmdb_ns = f'tmdb.{entity.kind}'
        tvdb_ns = f'tvdb.{entity.kind}'
        results.append({
            'entity_id': entity.id,
            'media_type': entity.kind,
            'title': entity.name,
            'original_title': attrs.get('original_title') or attrs.get('original_name'),
            'aliases': [
                a['name'] if isinstance(a, dict) else a
                for a in (attrs.get('aliases') or ())
                if (isinstance(a, str) and a) or (isinstance(a, dict) and isinstance(a.get('name'), str) and a['name'])
            ],
            'tmdb_id': int(ids[tmdb_ns]) if tmdb_ns in ids and ids[tmdb_ns].isdigit() else None,
            'tvdb_id': int(ids[tvdb_ns]) if tvdb_ns in ids and ids[tvdb_ns].isdigit() else None,
            'poster': entity.image_url,
            'release_date': attrs.get('release_date') or attrs.get('first_air_date'),
            'popularity': pop,
            'vote_count': votes,
            'genres': attrs.get('genres') or [],
            'genre_ids': attrs.get('genre_ids') or [],
            'runtime': attrs.get('runtime'),
            'vote_average': attrs.get('vote_average'),
            'original_language': attrs.get('original_language'),
            'origin_country': _normalize_origin_countries(attrs),
            'production_countries': _normalize_production_countries(attrs),
            '_exact': exact,
            '_rank': best_rank,
        })

    results.sort(key=lambda r: (0 if r['_exact'] else 1, -r['_rank'], -r['popularity'], -r['vote_count'], r['entity_id']))
    partial = saturated or len(results) > limit
    return results[:limit], partial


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
    rows, _ = await _ranked_screen_catalogue(
        db,
        query,
        media_type=media_type,
        limit=limit,
        min_runtime=min_runtime,
        excluded_genres=excluded_genres,
        tier1_only=tier1_only,
    )
    for r in rows:
        r.pop('_exact', None)
        r.pop('_rank', None)
    return rows


async def local_screen_candidates(
    db,
    term: str,
    media_type: str,
    *,
    page: int = 1,
    page_size: int = 24,
    min_runtime: int = 0,
    excluded_genres: list[int] | None = None,
    tier1_only: bool = True,
    predicate=None,
) -> tuple[dict, list[dict]]:
    """Adapter returning TMDB-shaped search candidates from local CatalogueEntity for browse_page.

    Uses a fixed, page-independent candidate window (FIXED_CANDIDATE_WINDOW) and applies
    caller-supplied `predicate(item)` BEFORE slicing `page` so ordering never shifts
    across pages and `has_more` / `partial` accurately reflect window coverage.
    """
    rows, saturated = await _ranked_screen_catalogue(
        db,
        term,
        media_type=media_type,
        limit=FIXED_CANDIDATE_WINDOW,
        min_runtime=min_runtime,
        excluded_genres=excluded_genres,
        tier1_only=tier1_only,
    )
    items = []
    for row in rows:
        if not row['tmdb_id']:
            continue
        genre_ids = list(row.get('genre_ids') or [])
        if not genre_ids:
            genre_ids = [
                g['id'] for g in row.get('genres') or []
                if isinstance(g, dict) and isinstance(g.get('id'), int) and g.get('slug') != 'awards-show'
            ]
        item = {
            'id': row['tmdb_id'],
            'poster_path': row['poster'],
            'popularity': row['popularity'],
            'vote_count': row['vote_count'],
            'vote_average': row.get('vote_average'),
            'genres': row.get('genres') or [],
            'genre_ids': genre_ids,
            'runtime': row.get('runtime'),
            'original_language': row.get('original_language'),
            'origin_country': row.get('origin_country') or [],
            'production_countries': row.get('production_countries') or [],
            'aliases': row.get('aliases') or [],
            'adult': False,
            '_local_catalogue': True,
            '_exact_alias_match': bool(row.get('_exact')),
        }
        if media_type == 'series':
            item['name'] = row['title']
            item['original_name'] = row['original_title'] or row['title']
            item['first_air_date'] = row['release_date']
        else:
            item['title'] = row['title']
            item['original_title'] = row['original_title'] or row['title']
            item['release_date'] = row['release_date']
        if predicate is not None and not predicate(item):
            continue
        items.append(item)
    start = (page - 1) * page_size
    sliced = items[start:start + page_size]
    has_more = len(items) > start + len(sliced)
    meta = {
        'page': page,
        'total_pages': max(1, (len(items) + page_size - 1) // page_size),
        'provider_more': has_more,
        'has_more': has_more,
        'feed_next': -1,
        'partial': saturated,
        '_local_catalogue': True,
    }
    return meta, sliced

"""Local PostgreSQL screen search projection & parity helpers (3.4.5).

Projects TMDB popularity, vote_count, runtime, original_language, origin/production
countries, original_title/original_name, and TheTVDB aliases from already-stored
MetadataSnapshot payloads onto CatalogueEntity so local screen search matches live
provider search on native, localized, and alternate titles with zero provider calls,
full anime-visibility parity, stable finalized pagination, and zero sequential scans.
"""
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import Boolean, Float, Integer, delete, func, or_, select, text

from core.catalog_search import matches_result_filters, search_rank
from core.game_search import normalized
from core.result_categories import default_excluded_categories
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot

TIER1_MIN_POPULARITY = 1.0
TIER1_MIN_VOTES = 250
# Fixed, page-independent candidate window guarantees deterministic ordering across pages.
FIXED_CANDIDATE_WINDOW = 500
WINDOW_KIND = 'screen_search_win'
WINDOW_TTL = timedelta(minutes=15)


def _now_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


def _sql_viewer_filter_clauses(
    *,
    kinds: list[str],
    min_runtime: int = 0,
    min_popularity: float = 0.0,
    min_votes: int = 0,
    min_score: float = 0.0,
    genres: list | None = None,
    start: str | None = None,
    end: str | None = None,
    apply_popularity_floor: bool = False,
):
    """Build SQL WHERE clauses so ineligible rows are eliminated BEFORE branch LIMIT."""
    clauses = [
        func.coalesce(CatalogueEntity.attributes['adult'].astext.cast(Boolean), False).is_(False),
        func.coalesce(CatalogueEntity.attributes['source_active'].astext.cast(Boolean), True).is_(True),
    ]
    if 'movie' in kinds and min_runtime:
        rt_expr = CatalogueEntity.attributes['runtime'].astext.cast(Float)
        clauses.append(or_(CatalogueEntity.kind != 'movie', rt_expr.is_(None), rt_expr == 0, rt_expr >= float(min_runtime)))
    if apply_popularity_floor and (min_popularity > 0 or min_votes > 0):
        pop_expr = func.coalesce(CatalogueEntity.attributes['popularity'].astext.cast(Float), 0.0)
        votes_expr = func.coalesce(CatalogueEntity.attributes['vote_count'].astext.cast(Integer), 0)
        eng = []
        if min_popularity > 0:
            eng.append(pop_expr >= float(min_popularity))
        if min_votes > 0:
            eng.append(votes_expr >= int(min_votes))
        clauses.append(or_(*eng))
    if min_score > 0:
        score_expr = func.coalesce(CatalogueEntity.attributes['vote_average'].astext.cast(Float), 0.0)
        clauses.append(score_expr >= float(min_score))
    if start or end:
        rel_expr = func.coalesce(
            CatalogueEntity.attributes['release_date'].astext,
            CatalogueEntity.attributes['first_air_date'].astext,
        )
        clauses.append(rel_expr.is_not(None))
        if start:
            clauses.append(func.left(rel_expr, 10) >= start[:10])
        if end:
            clauses.append(func.left(rel_expr, 10) <= end[:10])
    int_genres = [int(g) for g in (genres or ()) if isinstance(g, int)]
    if int_genres:
        clauses.append(
            text(
                "(EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(catalogue_entities.attributes->'genre_ids', '[]'::jsonb)) gid "
                "WHERE gid = ANY(:req_genre_strs)) "
                "OR EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(catalogue_entities.attributes->'genres', '[]'::jsonb)) gobj "
                "WHERE (gobj->>'id') = ANY(:req_genre_strs)))"
            ).bindparams(req_genre_strs=[str(g) for g in int_genres])
        )
    return clauses


async def _fetch_screen_candidates_indexed(
    db,
    q: str,
    kinds: list[str],
    *,
    branch_limit: int = FIXED_CANDIDATE_WINDOW,
    sql_filters: dict | None = None,
):
    """Run separate indexed branches (exact lower name, exact lower original_title,
    exact alias, pg_trgm name, pg_trgm original_title, partial pg_trgm aliases) with
    SQL viewer filters pushed down BEFORE branch limits so ineligible rows never crowd
    out eligible results and exact aliases are never crowded out by partial aliases."""
    q_lower = q.casefold()
    pat = f'%{q}%'
    orig_expr = func.coalesce(
        CatalogueEntity.attributes['original_title'].astext,
        CatalogueEntity.attributes['original_name'].astext,
    )
    pop_expr = func.coalesce(CatalogueEntity.attributes['popularity'].astext.cast(Float), 0.0)
    entities_by_id = {}
    saturated = False

    flt = sql_filters or {}
    exact_clauses = _sql_viewer_filter_clauses(
        kinds=kinds,
        min_runtime=flt.get('min_runtime', 0),
        min_score=flt.get('min_score', 0.0),
        genres=flt.get('genres'),
        start=flt.get('start'),
        end=flt.get('end'),
        apply_popularity_floor=False,
    )
    broad_clauses = _sql_viewer_filter_clauses(
        kinds=kinds,
        min_runtime=flt.get('min_runtime', 0),
        min_popularity=flt.get('min_popularity', 0.0),
        min_votes=flt.get('min_votes', 0),
        min_score=flt.get('min_score', 0.0),
        genres=flt.get('genres'),
        start=flt.get('start'),
        end=flt.get('end'),
        apply_popularity_floor=True,
    )

    def _collect(rows, limit_used):
        nonlocal saturated
        if len(rows) >= limit_used:
            saturated = True
        for ent in rows:
            entities_by_id.setdefault(ent.id, ent)

    exact_limit = max(100, branch_limit // 2)
    orig_limit = max(100, branch_limit // 2)
    alias_limit = max(100, branch_limit // 2)

    # Branch 1: Exact case-insensitive title (ix_catalogue_screen_lower_name)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(CatalogueEntity.kind.in_(kinds), func.lower(CatalogueEntity.name) == q_lower, *exact_clauses)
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
                    *exact_clauses,
                )
                .limit(exact_limit)
            )
        ).all(),
        exact_limit,
    )

    # Branch 3: Exact case-insensitive alias match (uses ix_catalogue_screen_aliases_trgm + SQL exact check)
    # Guarantees exact aliases are NEVER crowded out by hundreds of partial alias matches.
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(
                    CatalogueEntity.kind.in_(kinds),
                    CatalogueEntity.attributes.has_key('aliases'),
                    CatalogueEntity.attributes['aliases'].astext.ilike(pat),
                    text(
                        "EXISTS (SELECT 1 FROM jsonb_array_elements("
                        "CASE WHEN jsonb_typeof(catalogue_entities.attributes->'aliases') = 'array' "
                        "THEN catalogue_entities.attributes->'aliases' ELSE '[]'::jsonb END) a "
                        "WHERE lower(COALESCE(a->>'name', trim(both '\"' from a::text))) = :q_exact_alias)"
                    ).bindparams(q_exact_alias=q_lower),
                    *exact_clauses,
                )
                .limit(exact_limit)
            )
        ).all(),
        exact_limit,
    )

    # Branch 4: Indexed trigram title match (ix_catalogue_screen_name_trgm)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(CatalogueEntity.kind.in_(kinds), CatalogueEntity.name.ilike(pat), *broad_clauses)
                .order_by(pop_expr.desc(), CatalogueEntity.id.asc())
                .limit(branch_limit)
            )
        ).all(),
        branch_limit,
    )

    # Branch 5: Indexed trigram original title match (ix_catalogue_screen_orig_trgm)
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
                    *broad_clauses,
                )
                .order_by(pop_expr.desc(), CatalogueEntity.id.asc())
                .limit(orig_limit)
            )
        ).all(),
        orig_limit,
    )

    # Branch 6: Indexed partial trigram TVDB alias match (ix_catalogue_screen_aliases_trgm)
    _collect(
        (
            await db.scalars(
                select(CatalogueEntity)
                .where(
                    CatalogueEntity.kind.in_(kinds),
                    CatalogueEntity.attributes.has_key('aliases'),
                    CatalogueEntity.attributes['aliases'].astext.ilike(pat),
                    *broad_clauses,
                )
                .order_by(pop_expr.desc(), CatalogueEntity.id.asc())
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
    sql_filters: dict | None = None,
) -> tuple[list[dict], bool]:
    q = (query or '').strip()
    if len(q) < 2:
        return [], False
    kinds = [media_type] if media_type in ('movie', 'series') else ['movie', 'series']
    excluded = default_excluded_categories() if excluded_genres is None else excluded_genres

    flt = dict(sql_filters or {})
    flt.setdefault('min_runtime', min_runtime)
    if tier1_only:
        flt.setdefault('min_popularity', TIER1_MIN_POPULARITY)
        flt.setdefault('min_votes', TIER1_MIN_VOTES)

    branch_limit = FIXED_CANDIDATE_WINDOW if limit == FIXED_CANDIDATE_WINDOW else min(max(200, limit + 100), 1000)
    candidates, saturated = await _fetch_screen_candidates_indexed(
        db, q, kinds, branch_limit=branch_limit, sql_filters=flt
    )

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


async def _save_search_window(db, items: list[dict], *, partial: bool, media_type: str) -> int:
    """Persist a finalized ordered search window in its own committed transaction so
    cross-request continuations read the exact page-1 ordering without shifting on inserts."""
    from core.game_source_cache import session_factory

    stamp = _now_naive()
    win_id = secrets.randbelow(9_000_000) + 1
    async with session_factory(db.bind)() as wdb:
        await wdb.execute(
            delete(MetadataSnapshot).where(
                MetadataSnapshot.provider == 'internal',
                MetadataSnapshot.kind == WINDOW_KIND,
                MetadataSnapshot.expires_at <= stamp,
            )
        )
        wdb.add(
            MetadataSnapshot(
                provider='internal',
                kind=WINDOW_KIND,
                external_id=str(win_id),
                payload={'items': items, 'partial': partial, 'media_type': media_type},
                coverage={'count': len(items)},
                fetched_at=stamp,
                expires_at=stamp + WINDOW_TTL,
            )
        )
        await wdb.commit()
    return win_id


async def _load_search_window(db, win_id: int, media_type: str) -> tuple[list[dict], bool] | None:
    stamp = _now_naive()
    row = await db.scalar(
        select(MetadataSnapshot).where(
            MetadataSnapshot.provider == 'internal',
            MetadataSnapshot.kind == WINDOW_KIND,
            MetadataSnapshot.external_id == str(win_id),
            MetadataSnapshot.expires_at > stamp,
        )
    )
    if not row or not isinstance(row.payload, dict) or row.payload.get('media_type') != media_type:
        return None
    return list(row.payload.get('items') or ()), bool(row.payload.get('partial'))


async def _recheck_screen_visibility(db, items: list[dict], media_type: str) -> list[dict]:
    """Enforce current local adult/source_active visibility at delivery on finalized pages."""
    if not items:
        return []
    ns = f'tmdb.{media_type}'
    ids = [str(item['id']) for item in items if item.get('id')]
    rows = (
        await db.execute(
            select(CatalogueIdentity.external_id, CatalogueEntity.attributes)
            .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
            .where(
                CatalogueIdentity.namespace == ns,
                CatalogueIdentity.external_id.in_(ids),
                CatalogueEntity.kind == media_type,
            )
        )
    ).all()
    by_id = {ext_id: (attrs or {}) for ext_id, attrs in rows}
    visible = []
    for item in items:
        attrs = by_id.get(str(item.get('id')))
        if attrs is None:
            continue
        if attrs.get('adult') is True or attrs.get('source_active') is False:
            continue
        visible.append(item)
    return visible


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
    sql_filters: dict | None = None,
    window_id: int | None = None,
) -> tuple[dict, list[dict]]:
    """Adapter returning TMDB-shaped search candidates from local CatalogueEntity for browse_page.

    Pushes SQL viewer filters BEFORE the fixed candidate window, finalizes page 1's ordered
    result list into a short-lived snapshot (`window_id`) when `has_more` is True so mid-pagination
    catalogue inserts never shift pages or cause duplicates, and rechecks live visibility at delivery.
    """
    items = None
    saturated = False
    active_win_id = window_id

    if window_id and window_id > 0:
        loaded = await _load_search_window(db, window_id, media_type)
        if loaded is not None:
            items, saturated = loaded

    if items is None:
        rows, saturated = await _ranked_screen_catalogue(
            db,
            term,
            media_type=media_type,
            limit=FIXED_CANDIDATE_WINDOW,
            min_runtime=min_runtime,
            excluded_genres=excluded_genres,
            tier1_only=tier1_only,
            sql_filters=sql_filters,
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

        if len(items) > page_size:
            active_win_id = await _save_search_window(db, items, partial=saturated, media_type=media_type)
        else:
            active_win_id = -1

    start = (page - 1) * page_size
    sliced = items[start:start + page_size]
    if window_id and window_id > 0:
        sliced = await _recheck_screen_visibility(db, sliced, media_type)
    has_more = len(items) > start + page_size
    meta = {
        'page': page,
        'total_pages': max(1, (len(items) + page_size - 1) // page_size),
        'provider_more': has_more,
        'has_more': has_more,
        'feed_next': active_win_id if (has_more and active_win_id and active_win_id > 0) else -1,
        'partial': saturated,
        '_local_catalogue': True,
    }
    return meta, sliced

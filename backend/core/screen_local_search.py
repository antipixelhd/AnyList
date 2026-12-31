"""Local PostgreSQL screen search projection & stateless candidate retrieval (3.4.5).

Projects TMDB popularity, vote_count, runtime, original_language, origin/production
countries, original_title/original_name, and TheTVDB aliases from already-stored
MetadataSnapshot payloads onto CatalogueEntity so local screen search matches live
provider search on native, localized, and alternate titles with zero provider calls,
zero DB writes on read, zero extra DB connections, full anime & adult visibility
enforcement across both CatalogueEntity and legacy Media, and zero sequential scans.
"""
from datetime import datetime
import logging
import time
from sqlalchemy import Boolean, Float, Integer, case, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import load_only

from core.catalog_search import (
    matches_result_filters,
    fuzzy_name_match,
    search_rank,
    search_normalize,
    title_ends_with_world_premiere,
    title_substring,
)
from core.game_search import normalized
from core.discovery_policy import numeric
from core.result_categories import default_excluded_categories
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot

TIER1_MIN_POPULARITY = 1.0
TIER1_MIN_VOTES = 250
FIXED_CANDIDATE_WINDOW = 500
logger = logging.getLogger(__name__)
_CTS_FALLBACK_COOLDOWN_SECONDS = 60.0
_cts_fallback_until: dict[int, float] = {}
_NUMERIC_TEXT = r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"


def _json_number(field, cast_type):
    """Cast a JSON number only after validating its textual representation."""
    raw = CatalogueEntity.attributes[field].astext
    return case((raw.op('~')(_NUMERIC_TEXT), raw.cast(cast_type)), else_=None)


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


async def project_screen_batch(db, *, after_id: int = 0, limit: int = 1000) -> tuple[int | None, int]:
    """Advance by inspected IDs even if a batch contains no publishable fields."""
    if not 1 <= limit <= 5000 or after_id < 0:
        raise ValueError('Invalid projection window')
    row = (await db.execute(text("""
        WITH batch AS MATERIALIZED (
            SELECT id, kind FROM catalogue_entities
            WHERE kind IN ('movie', 'series') AND id > :after_id
            ORDER BY id LIMIT :limit
        ), sources AS MATERIALIZED (
            SELECT DISTINCT ON (b.id, s.provider) b.id, s.provider, s.payload
            FROM batch b
            JOIN catalogue_metadata_snapshots s ON s.entity_id=b.id AND s.kind=b.kind
            JOIN catalogue_identities i ON i.entity_id=b.id AND i.external_id=s.external_id
                AND i.namespace=s.provider || '.' || b.kind
            WHERE s.provider IN ('tmdb','tvdb') AND s.payload IS NOT NULL
              AND (s.expires_at IS NULL OR s.expires_at > now() AT TIME ZONE 'UTC')
              AND s.payload->>'id'=s.external_id
            ORDER BY b.id, s.provider, s.fetched_at DESC NULLS LAST, s.id DESC
        ), fields AS (
            SELECT s.id, s.provider, f.key, f.value
            FROM sources s CROSS JOIN LATERAL jsonb_each(
                CASE WHEN s.provider='tmdb' THEN jsonb_build_object(
                    'original_title', coalesce(nullif(s.payload->>'original_title',''),
                                               nullif(s.payload->>'original_name','')),
                    'popularity', s.payload->'popularity',
                    'vote_count', s.payload->'vote_count',
                    'runtime', nullif(s.payload->'runtime','0'::jsonb),
                    'original_language', nullif(s.payload->>'original_language',''),
                    'origin_countries', s.payload->'origin_country',
                    'production_countries', (
                        SELECT jsonb_agg(DISTINCT upper(c->>'iso_3166_1'))
                        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(s.payload->'production_countries')='array'
                            THEN s.payload->'production_countries' ELSE '[]' END) c
                        WHERE nullif(c->>'iso_3166_1','') IS NOT NULL)
                ) ELSE jsonb_build_object('aliases', (
                    SELECT jsonb_agg(DISTINCT a->>'name' ORDER BY a->>'name')
                    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(s.payload->'aliases')='array'
                        THEN s.payload->'aliases' ELSE '[]' END) a
                    WHERE nullif(trim(a->>'name'),'') IS NOT NULL
                )) END
            ) f
            WHERE f.value NOT IN ('null'::jsonb, '[]'::jsonb)
              AND (f.key NOT IN ('popularity','vote_count','runtime') OR jsonb_typeof(f.value)='number')
        ), patches AS (
            SELECT e.id, jsonb_object_agg(f.key,f.value) attrs,
                   jsonb_object_agg('attributes.' || f.key,f.provider) provenance
            FROM fields f JOIN catalogue_entities e ON e.id=f.id
            WHERE NOT (e.protected_fields ? ('attributes.' || f.key))
              AND e.attributes->f.key IS NULL
            GROUP BY e.id
        ), changed AS (
            UPDATE catalogue_entities e
            SET attributes=p.attrs || e.attributes, field_sources=p.provenance || e.field_sources
            FROM patches p WHERE p.id=e.id AND NOT EXISTS (
                SELECT FROM jsonb_object_keys(p.provenance) k WHERE e.protected_fields ? k
            )
            RETURNING e.id
        )
        SELECT max(id), (SELECT count(*) FROM changed) FROM batch
    """), {'limit': limit, 'after_id': after_id})).one()
    return row[0], row[1]


async def project_screen_search_attributes(db, *, limit: int = 5000) -> int:
    """Single-window compatibility helper. Use project_screen_batch for full passes."""
    _, updated = await project_screen_batch(db, limit=limit)
    return updated


async def mirrored_title(db, kind: str, native: int, *, preview=False):
    """Reuse a typed, current mirror observation without loading credits for previews."""
    from core.config import settings
    from fastapi import HTTPException

    if not settings.local_screen_search_enabled:
        return None
    s, i, e = MetadataSnapshot, CatalogueIdentity, CatalogueEntity
    fields = ('id', 'title', 'name', 'original_title', 'original_name', 'original_language', 'origin_country', 'production_countries',
              'overview', 'genres', 'poster_path', 'backdrop_path', 'release_date', 'first_air_date',
              'adult', 'runtime', 'vote_average')
    payload = (func.jsonb_strip_nulls(func.jsonb_build_object(
        *(arg for key in fields for arg in (text(f"'{key}'"), s.payload[key]))
    )) if preview else s.payload)
    row = (await db.execute(
        select(e.name, e.attributes, payload).select_from(i)
        .join(e, e.id == i.entity_id)
        .outerjoin(s, (s.entity_id == i.entity_id) & (s.provider == 'tmdb') &
                   (s.kind == kind) & (s.external_id == i.external_id) &
                   (s.expires_at > func.timezone('UTC', func.now())))
        .where(i.namespace == f'tmdb.{kind}', i.external_id == str(native), e.kind == kind)
    )).one_or_none()
    if not row:
        return None
    entity_name, attrs, data = row
    if (
        attrs.get('adult')
        or attrs.get('source_active') is False
        or title_ends_with_world_premiere({
            'title': entity_name,
            'original_title': attrs.get('original_title') or attrs.get('original_name'),
        })
    ):
        raise HTTPException(404, 'Title not found')
    if not isinstance(data, dict) or data.get('id') != native:
        return None
    if data.get('adult') or title_ends_with_world_premiere(data):
        raise HTTPException(404, 'Title not found')
    if not data.get('title' if kind == 'movie' else 'name') or not isinstance(data.get('genres'), list):
        return None
    if not preview and (not isinstance(data.get('external_ids'), dict)
                        or (kind == 'series' and not isinstance(data.get('seasons'), list))):
        return None
    return data


_MOVIE_DISCOVERY_SNAPSHOT_FIELDS = (
    'id', 'title', 'original_title', 'status', 'adult', 'runtime',
    'popularity', 'vote_count', 'vote_average', 'original_language',
    'origin_country', 'production_countries', 'poster_path', 'genres',
    'release_date', 'release_dates', 'watch/providers',
)
_SERIES_DISCOVERY_SNAPSHOT_FIELDS = (
    'id', 'name', 'original_name', 'status', 'adult',
    'popularity', 'vote_count', 'vote_average', 'original_language',
    'origin_country', 'production_countries', 'poster_path', 'genres',
    'first_air_date', 'seasons', 'number_of_seasons',
    'next_episode_to_air', 'last_episode_to_air', 'networks', 'watch/providers',
)
_SERIES_SEASON_SNAPSHOT_FIELDS = (
    'id', 'first_air_date', 'status', 'number_of_seasons',
    'seasons', 'last_episode_to_air', 'next_episode_to_air',
)


async def local_tmdb_discovery_snapshots(
    db,
    media_type: str,
    tmdb_ids,
    *,
    fresh_since: datetime | None = None,
) -> dict[int, dict]:
    """Batch-load compact TMDB discovery/event fields from local MetadataSnapshot rows."""
    from core.config import settings

    if not settings.local_screen_search_enabled or media_type not in ('movie', 'series'):
        return {}
    ids = sorted({int(i) for i in tmdb_ids if isinstance(i, int) and not isinstance(i, bool) and i > 0})
    if not ids:
        return {}
    s = MetadataSnapshot
    fields = _MOVIE_DISCOVERY_SNAPSHOT_FIELDS if media_type == 'movie' else _SERIES_DISCOVERY_SNAPSHOT_FIELDS
    projected = func.jsonb_strip_nulls(func.jsonb_build_object(
        *(arg for key in fields for arg in (text(f"'{key}'"), s.payload[key]))
    ))
    clauses = [
        s.provider == 'tmdb',
        s.kind == media_type,
        s.external_id.in_([str(i) for i in ids]),
        s.payload.is_not(None),
        or_(s.expires_at.is_(None), s.expires_at > func.timezone('UTC', func.now())),
    ]
    if fresh_since is not None:
        clauses.append(s.fetched_at >= fresh_since)
    rows = (await db.execute(select(s.external_id, projected).where(*clauses))).all()
    result = {}
    for ext_id, data in rows:
        if not ext_id.isdigit() or not isinstance(data, dict):
            continue
        native = int(ext_id)
        if data.get('id') != native:
            continue
        if not isinstance(data.get('watch/providers'), dict):
            continue
        if media_type == 'movie' and not isinstance(data.get('release_dates'), dict):
            continue
        if media_type == 'series' and not isinstance(data.get('seasons'), list):
            continue
        result[native] = data
    return result


async def local_tmdb_season_snapshots(db, tmdb_ids) -> dict[int, dict]:
    """Batch-load compact TMDB season fields from local MetadataSnapshot rows."""
    from core.config import settings

    if not settings.local_screen_search_enabled:
        return {}
    ids = sorted({int(i) for i in tmdb_ids if isinstance(i, int) and not isinstance(i, bool) and i > 0})
    if not ids:
        return {}
    s = MetadataSnapshot
    projected = func.jsonb_strip_nulls(func.jsonb_build_object(
        *(arg for key in _SERIES_SEASON_SNAPSHOT_FIELDS for arg in (text(f"'{key}'"), s.payload[key]))
    ))
    rows = (await db.execute(
        select(s.external_id, projected).where(
            s.provider == 'tmdb',
            s.kind == 'series',
            s.external_id.in_([str(i) for i in ids]),
            s.payload.is_not(None),
            or_(s.expires_at.is_(None), s.expires_at > func.timezone('UTC', func.now())),
        )
    )).all()
    result = {}
    for ext_id, data in rows:
        if ext_id.isdigit() and isinstance(data, dict):
            native = int(ext_id)
            if data.get('id') == native and isinstance(data.get('seasons'), list):
                result[native] = data
    return result


async def authoritative_catalogue_visibility(db, media_type: str, tmdb_ids: set[int]) -> dict[int, dict]:
    """Load current authoritative CatalogueEntity visibility metadata for legacy Media rows
    so adult, removed, or anime-reclassified catalogue records cannot leak via older Media rows."""
    if not tmdb_ids:
        return {}
    ns = f'tmdb.{media_type}'
    rows = (
        await db.execute(
            select(CatalogueIdentity.external_id, CatalogueEntity.name, CatalogueEntity.attributes)
            .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
            .where(
                CatalogueIdentity.namespace == ns,
                CatalogueIdentity.external_id.in_([str(i) for i in tmdb_ids]),
                CatalogueEntity.kind == media_type,
            )
        )
    ).all()
    result = {}
    for ext_id, entity_name, attrs in rows:
        if ext_id.isdigit():
            a = attrs or {}
            result[int(ext_id)] = {
                'title': entity_name,
                'original_title': a.get('original_title') or a.get('original_name'),
                'adult': a.get('adult') is True,
                'source_active': a.get('source_active') is not False,
                'genres': a.get('genres') or [],
                'genre_ids': a.get('genre_ids') or [],
                'runtime': a.get('runtime'),
                'original_language': a.get('original_language'),
                'origin_country': _normalize_origin_countries(a),
                'production_countries': _normalize_production_countries(a),
            }
    return result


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
        ~CatalogueEntity.name.op('~*')(r'\yworld\s+premiere[^[:alnum:]_]*$'),
    ]
    if 'movie' in kinds and min_runtime:
        rt_expr = _json_number('runtime', Float)
        clauses.append(or_(CatalogueEntity.kind != 'movie', rt_expr.is_(None), rt_expr == 0, rt_expr >= float(min_runtime)))
    if apply_popularity_floor and (min_popularity > 0 or min_votes > 0):
        pop_expr = func.coalesce(_json_number('popularity', Float), 0.0)
        votes_expr = func.coalesce(_json_number('vote_count', Integer), 0)
        eng = []
        if min_popularity > 0:
            eng.append(pop_expr >= float(min_popularity))
        if min_votes > 0:
            eng.append(votes_expr >= int(min_votes))
        clauses.append(or_(*eng))
    if min_score > 0:
        score_expr = func.coalesce(_json_number('vote_average', Float), 0.0)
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
    SQL viewer filters pushed down BEFORE branch limits."""
    from core.title_search_index import cts_available, fetch_screen_candidates_fast
    bind_key = id(getattr(db, 'bind', None))
    if await cts_available(db) and time.monotonic() >= _cts_fallback_until.get(bind_key, 0.0):
        try:
            return await fetch_screen_candidates_fast(
                db, q, kinds, branch_limit=branch_limit, sql_filters=sql_filters
            )
        except SQLAlchemyError:
            # The compact projection is an optimization. A stale or partially
            # migrated projection must not turn title search into a 500. The
            # entity query below has the same bounded candidate contract and
            # remains the recovery path until the projection is healthy again.
            logger.warning("Compact screen search failed; using entity fallback", exc_info=True)
            await db.rollback()
            _cts_fallback_until[bind_key] = time.monotonic() + _CTS_FALLBACK_COOLDOWN_SECONDS
    q_lower = q.lower()
    orig_expr = func.coalesce(
        CatalogueEntity.attributes['original_title'].astext,
        CatalogueEntity.attributes['original_name'].astext,
    )
    pop_expr = func.coalesce(_json_number('popularity', Float), 0.0)
    entities_by_id = {}
    candidates = select(CatalogueEntity).options(load_only(
        CatalogueEntity.id, CatalogueEntity.name, CatalogueEntity.kind,
        CatalogueEntity.image_url, CatalogueEntity.attributes,
    ))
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
                candidates.where(CatalogueEntity.kind.in_(kinds), func.lower(CatalogueEntity.name) == q_lower, *exact_clauses)
                .limit(exact_limit)
            )
        ).all(),
        exact_limit,
    )

    # Branch 2: Exact case-insensitive original title (ix_catalogue_screen_lower_orig)
    _collect(
        (
            await db.scalars(
                candidates.where(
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
    _collect(
        (
            await db.scalars(
                candidates.where(
                    CatalogueEntity.kind.in_(kinds),
                    CatalogueEntity.attributes.has_key('aliases'),
                    title_substring(CatalogueEntity.attributes['aliases'].astext, q),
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
                candidates.where(CatalogueEntity.kind.in_(kinds), title_substring(CatalogueEntity.name, q), *broad_clauses)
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
                candidates.where(
                    CatalogueEntity.kind.in_(kinds),
                    or_(
                        CatalogueEntity.attributes.has_key('original_title'),
                        CatalogueEntity.attributes.has_key('original_name'),
                    ),
                    title_substring(orig_expr, q),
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
                candidates.where(
                    CatalogueEntity.kind.in_(kinds),
                    CatalogueEntity.attributes.has_key('aliases'),
                    title_substring(CatalogueEntity.attributes['aliases'].astext, q),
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
            ).order_by(CatalogueIdentity.id.desc())
        )
    ).all()
    # Prefer the earliest bound identity when a series also owns season IDs.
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
    preview: bool = False,
    typo_only: bool = False,
) -> tuple[list[dict], bool]:
    from core import local_search_ram, ram_warmer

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

    cache_key = local_search_ram.make_key(
        db,
        'screen_title',
        q.casefold(),
        tuple(kinds),
        int(limit),
        int(min_runtime or 0),
        tuple(sorted(excluded)),
        bool(tier1_only),
        flt,
        bool(preview),
        bool(typo_only),
    )
    if cache_key is not None:
        ram_warmer.record_touch('search_screen', f'{media_type or "all"}:{q.casefold()}')
        cached = local_search_ram.get(cache_key)
        if cached is not None:
            return cached['results'], bool(cached['partial'])

    branch_limit = FIXED_CANDIDATE_WINDOW if limit == FIXED_CANDIDATE_WINDOW else min(max(200, limit + 100), 1000)
    if preview or typo_only:
        from core.quick_local import title_candidates
        rows = await title_candidates(db, q, tuple(kinds), typo_only=typo_only)
        candidates = [(row, {f'tmdb.{row.kind}':row.native}) for row in rows]
        saturated = False
    else:
        try:
            candidates, saturated = await _fetch_screen_candidates_indexed(
                db, q, kinds, branch_limit=branch_limit, sql_filters=flt
            )
        except (SQLAlchemyError, TypeError, ValueError, AttributeError):
            logger.warning("Local screen candidate search failed; continuing without local candidates", exc_info=True)
            candidates, saturated = [], False
        # A numeral/article variant may have no useful trigram overlap with
        # the stored spelling ("Witcher 4" versus "The Witcher IV"). Reuse
        # one indexed distinctive token only after the normal bounded query
        # misses, then apply the full normalized matcher below.
        credible = any(
            fuzzy_name_match(q, name, threshold=.72)
            for entity, _ in candidates for name in screen_searchable_names(entity)
        )
        if not credible:
            tokens = [token for token in search_normalize(q).split() if len(token) >= 3]
            if tokens:
                original = {entity.id: (entity, ids) for entity, ids in candidates}
                try:
                    fallback, fallback_saturated = await _fetch_screen_candidates_indexed(
                        db, max(tokens, key=len), kinds, branch_limit=branch_limit, sql_filters=flt
                    )
                except (SQLAlchemyError, TypeError, ValueError, AttributeError):
                    logger.warning("Local screen token fallback failed; keeping initial candidates", exc_info=True)
                    fallback, fallback_saturated = [], False
                original.update({entity.id: (entity, ids) for entity, ids in fallback
                    if any(fuzzy_name_match(q, name, threshold=.72)
                           for name in screen_searchable_names(entity))})
                candidates = list(original.values())
                saturated = saturated or fallback_saturated

    results = []
    from core.quick_search_intent import acronym_query_key, title_acronyms

    q_norm = search_normalize(q)
    q_acr = acronym_query_key(q)
    for entity, ids in candidates:
        try:
            attrs = entity.attributes or {}
            if attrs.get('adult') is True or attrs.get('source_active') is False:
                continue
            names = screen_searchable_names(entity)
            exact = any(normalized(n) == q_norm for n in names)
            pop = numeric(attrs.get('popularity')) or 0.0
            votes = int(numeric(attrs.get('vote_count')) or 0)
            if tier1_only and not exact and pop < TIER1_MIN_POPULARITY and votes < TIER1_MIN_VOTES:
                continue
            raw_genres = attrs.get('genres')
            genres = raw_genres if isinstance(raw_genres, list) else []
            raw_genre_ids = attrs.get('genre_ids')
            genre_ids = [value for value in raw_genre_ids if isinstance(value, (int, str))] \
                if isinstance(raw_genre_ids, list) else []
            release_date = attrs.get('release_date') or attrs.get('first_air_date')
            if not isinstance(release_date, str):
                release_date = None
            item_meta = {
                'title': entity.name,
                'original_title': attrs.get('original_title') or attrs.get('original_name'),
                'genres': genres,
                'genre_ids': genre_ids,
                'runtime': numeric(attrs.get('runtime')),
            }
            if not matches_result_filters(item_meta, entity.kind, min_runtime=min_runtime, excluded_genres=excluded):
                continue
            best_rank = max((search_rank(q_norm, {'name': normalized(n)}) for n in names), default=0)
            if q_acr and q_acr in title_acronyms(entity.name, tuple(names[1:])):
                best_rank = max(best_rank, 76.0)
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
            'release_date': release_date,
            'popularity': pop,
            'vote_count': votes,
            'genres': genres,
            'genre_ids': genre_ids,
            'runtime': numeric(attrs.get('runtime')),
            'vote_average': numeric(attrs.get('vote_average')),
            'original_language': attrs.get('original_language'),
            'origin_country': _normalize_origin_countries(attrs),
            'production_countries': _normalize_production_countries(attrs),
            '_exact': exact,
            '_rank': best_rank,
            })
        except (TypeError, ValueError, AttributeError):
            logger.warning("Skipping malformed local screen candidate", exc_info=True)

    results.sort(key=lambda r: (0 if r['_exact'] else 1, -r['_rank'], -r['popularity'], -r['vote_count'], r['entity_id']))
    partial = saturated or len(results) > limit
    final_results = results[:limit]
    if cache_key is not None:
        local_search_ram.set_result(
            cache_key,
            {'results': final_results, 'partial': partial},
            is_empty=not final_results,
        )
    return final_results, partial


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
    min_runtime: int = 0,
    excluded_genres: list[int] | None = None,
    tier1_only: bool = True,
    predicate=None,
    sql_filters: dict | None = None,
    preview: bool = False,
) -> tuple[list[dict], bool]:
    """Return the complete filtered, live-visibility-checked list of TMDB-shaped local
    CatalogueEntity candidates (stateless, single-session, zero DB writes) plus `partial`."""
    options = dict(media_type=media_type, limit=FIXED_CANDIDATE_WINDOW,
                   min_runtime=min_runtime, excluded_genres=excluded_genres,
                   tier1_only=tier1_only, sql_filters=sql_filters)
    rows, saturated = await _ranked_screen_catalogue(db, term, preview=preview, **options)
    if not preview and not rows and len(term.strip()) >= 5:
        # A miss on literal names/aliases can still have a typo hit in the
        # indexed first response. Reuse its bounded token check before expanding.
        rows, _ = await _ranked_screen_catalogue(db, term, typo_only=True, **options)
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
    return items, saturated


async def local_screen_browse_candidates(
    db,
    media_type: str,
    *,
    sort: str,
    filters: dict,
    show_anime: bool,
    offset: int = 0,
    limit: int = 24,
) -> tuple[list[dict], int, bool]:
    """Page curated Movies/Series Browse sorts ('oldest', 'title') directly from local CatalogueEntity."""
    from core.browse import anime_visible, matches
    from core.browse_programming import wrestling_program

    if media_type not in ('movie', 'series') or sort not in ('oldest', 'title'):
        return [], offset, False

    rel_expr = func.coalesce(
        CatalogueEntity.attributes['release_date'].astext,
        CatalogueEntity.attributes['first_air_date'].astext,
    )
    clauses = [
        CatalogueEntity.kind == media_type,
        CatalogueIdentity.namespace == f'tmdb.{media_type}',
        *_sql_viewer_filter_clauses(
            kinds=[media_type],
            min_runtime=filters.get('min_runtime', 0),
            min_popularity=filters.get('min_popularity', 0.0),
            min_votes=filters.get('min_votes', 0),
            min_score=filters.get('min_score', 0.0),
            start=filters.get('start'),
            end=filters.get('end'),
            apply_popularity_floor=True,
        ),
    ]
    # Multi-genre Browse uses AND semantics (every chosen genre must match).
    for idx, gid in enumerate(g for g in (filters.get('genres') or ()) if isinstance(g, int)):
        pname = f'req_browse_genre_{idx}'
        clauses.append(
            text(
                f"(EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(catalogue_entities.attributes->'genre_ids', '[]'::jsonb)) gid "
                f"WHERE gid = :{pname}) "
                f"OR EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(catalogue_entities.attributes->'genres', '[]'::jsonb)) gobj "
                f"WHERE (gobj->>'id') = :{pname}))"
            ).bindparams(**{pname: str(gid)})
        )
    if sort == 'oldest' or filters.get('require_release'):
        clauses.append(rel_expr.is_not(None))
        clauses.append(rel_expr != '')
    if filters.get('require_poster'):
        clauses.append(CatalogueEntity.image_url.is_not(None))
        clauses.append(CatalogueEntity.image_url != '')

    stmt = (
        select(CatalogueEntity, CatalogueIdentity.external_id)
        .options(load_only(
            CatalogueEntity.id, CatalogueEntity.name, CatalogueEntity.kind,
            CatalogueEntity.image_url, CatalogueEntity.attributes,
        ))
        .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
        .where(*clauses)
    )
    if sort == 'oldest':
        stmt = stmt.order_by(rel_expr.asc().nullslast(), CatalogueEntity.id.asc())
    else:
        stmt = stmt.order_by(func.lower(CatalogueEntity.name).asc(), CatalogueEntity.id.asc())

    predicate = {k: v for k, v in filters.items() if k != 'sort'}
    items, seen = [], set()
    consumed = max(0, offset)
    batch_size = max(limit * 2, 60)
    exhausted = False
    for _ in range(4):
        raw_rows = (await db.execute(stmt.offset(consumed).limit(batch_size + 1))).all()
        if not raw_rows:
            exhausted = True
            break
        batch = raw_rows[:batch_size]
        batch_has_more = len(raw_rows) > batch_size
        for entity, ext_id in batch:
            consumed += 1
            if not ext_id.isdigit():
                continue
            tid = int(ext_id)
            if tid in seen:
                continue
            attrs = entity.attributes or {}
            if attrs.get('adult') is True or attrs.get('source_active') is False:
                continue
            genre_ids = list(attrs.get('genre_ids') or [])
            if not genre_ids:
                genre_ids = [
                    g['id'] for g in attrs.get('genres') or []
                    if isinstance(g, dict) and isinstance(g.get('id'), int) and g.get('slug') != 'awards-show'
                ]
            item = {
                'id': tid,
                'poster_path': entity.image_url,
                'popularity': numeric(attrs.get('popularity')) or 0.0,
                'vote_count': int(numeric(attrs.get('vote_count')) or 0),
                'vote_average': numeric(attrs.get('vote_average')),
                'genres': attrs.get('genres') or [],
                'genre_ids': genre_ids,
                'runtime': attrs.get('runtime'),
                'original_language': attrs.get('original_language'),
                'origin_country': _normalize_origin_countries(attrs),
                'production_countries': _normalize_production_countries(attrs),
                'adult': False,
                '_local_catalogue': True,
            }
            rel = attrs.get('release_date') or attrs.get('first_air_date')
            if media_type == 'series':
                item['name'] = entity.name
                item['original_name'] = attrs.get('original_title') or attrs.get('original_name') or entity.name
                item['first_air_date'] = rel
            else:
                item['title'] = entity.name
                item['original_title'] = attrs.get('original_title') or attrs.get('original_name') or entity.name
                item['release_date'] = rel
            if wrestling_program(item) or not anime_visible(item, show_anime):
                continue
            if not matches(item, media_type=media_type, **predicate):
                continue
            seen.add(tid)
            items.append(item)
            if len(items) == limit + 1:
                consumed -= 1  # Keep lookahead item unconsumed for the next page.
                return items[:limit], consumed, True
        if not batch_has_more:
            exhausted = True
            break
    return items[:limit], consumed, not exhausted


def screen_deep_scope(media_type: str, sort: str, filters: dict, show_anime: bool, limit: int) -> str:
    from core.browse_deep_paging import deep_scope
    return deep_scope('sk', {
        'media_type': media_type,
        'sort': sort,
        'show_anime': bool(show_anime),
        'genres': sorted(filters.get('genres') or (), key=str),
        'start': filters.get('start'),
        'end': filters.get('end'),
        'min_score': float(filters.get('min_score') or 0),
        'min_runtime': int(filters.get('min_runtime') or 0),
        'excluded_genres': sorted(int(g) for g in (filters.get('excluded_genres') or ())),
        'min_votes': int(filters.get('min_votes') or 0),
        'min_popularity': float(filters.get('min_popularity') or 0),
        'require_release': bool(filters.get('require_release')),
        'require_poster': bool(filters.get('require_poster')),
        'limit': int(limit),
    })


def _screen_sort_values(sort: str, item: dict) -> list:
    rel = item.get('release_date') or item.get('first_air_date') or None
    if sort in ('oldest', 'newest'):
        return [rel]
    if sort == 'title':
        return [(item.get('title') or item.get('name') or '').lower()]
    if sort == 'score':
        return [float(numeric(item.get('vote_average')) or 0.0), int(numeric(item.get('vote_count')) or 0)]
    return [float(numeric(item.get('popularity')) or 0.0), int(numeric(item.get('vote_count')) or 0)]


def screen_deep_cursor_from_item(
    media_type: str,
    sort: str,
    filters: dict,
    show_anime: bool,
    limit: int,
    item: dict,
    entity_id: int = 0,
) -> str | None:
    from core.browse_deep_paging import encode_deep_cursor
    if media_type not in ('movie', 'series') or sort not in ('oldest', 'title', 'newest', 'popular', 'score', 'trending'):
        return None
    scope = screen_deep_scope(media_type, sort, filters, show_anime, limit)
    return encode_deep_cursor('sk', scope, _screen_sort_values(sort, item), max(0, int(entity_id)))


async def local_screen_keyset_browse(
    db,
    media_type: str,
    *,
    sort: str,
    filters: dict,
    show_anime: bool,
    cursor: str | None = None,
    limit: int = 24,
) -> tuple[list[dict], str | None, bool]:
    """Keyset-paginated local Movies/Series browse backed by `local_search_ram` singleflight LRU."""
    from core.browse import anime_visible, matches
    from core.browse_cursor import ExpiredSearchCursor, InvalidSearchCursor
    from core.browse_deep_paging import (
        DeepCursorExpired,
        DeepCursorInvalid,
        cached_deep_page,
        decode_deep_cursor,
        encode_deep_cursor,
        keyset_predicate,
    )
    from core.browse_programming import wrestling_program

    if media_type not in ('movie', 'series') or sort not in ('oldest', 'title', 'newest', 'popular', 'score', 'trending'):
        return [], None, False

    scope = screen_deep_scope(media_type, sort, filters, show_anime, limit)
    after_values = None
    after_id = None
    if cursor:
        try:
            decoded = decode_deep_cursor(cursor, 'sk', scope)
        except DeepCursorExpired:
            raise ExpiredSearchCursor('Search cursor expired') from None
        except DeepCursorInvalid:
            raise InvalidSearchCursor('Invalid search cursor') from None
        if decoded is None:
            raise InvalidSearchCursor('Invalid search cursor')
        after_values, after_id = decoded

    async def _build() -> dict:
        rel_expr = func.coalesce(
            CatalogueEntity.attributes['release_date'].astext,
            CatalogueEntity.attributes['first_air_date'].astext,
        )
        pop_expr = func.coalesce(_json_number('popularity', Float), 0.0)
        votes_expr = func.coalesce(_json_number('vote_count', Integer), 0)
        score_expr = func.coalesce(_json_number('vote_average', Float), 0.0)
        title_expr = func.lower(CatalogueEntity.name)

        clauses = [
            CatalogueEntity.kind == media_type,
            CatalogueIdentity.namespace == f'tmdb.{media_type}',
            *_sql_viewer_filter_clauses(
                kinds=[media_type],
                min_runtime=filters.get('min_runtime', 0),
                min_popularity=filters.get('min_popularity', 0.0),
                min_votes=filters.get('min_votes', 0),
                min_score=filters.get('min_score', 0.0),
                start=filters.get('start'),
                end=filters.get('end'),
                apply_popularity_floor=True,
            ),
        ]
        for idx, gid in enumerate(g for g in (filters.get('genres') or ()) if isinstance(g, int)):
            pname = f'req_kset_genre_{idx}'
            clauses.append(
                text(
                    f"(EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(catalogue_entities.attributes->'genre_ids', '[]'::jsonb)) gid "
                    f"WHERE gid = :{pname}) "
                    f"OR EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(catalogue_entities.attributes->'genres', '[]'::jsonb)) gobj "
                    f"WHERE (gobj->>'id') = :{pname}))"
                ).bindparams(**{pname: str(gid)})
            )
        if sort in ('oldest', 'newest') or filters.get('require_release'):
            clauses.append(rel_expr.is_not(None))
            clauses.append(rel_expr != '')
        if filters.get('require_poster'):
            clauses.append(CatalogueEntity.image_url.is_not(None))
            clauses.append(CatalogueEntity.image_url != '')

        if after_values is not None and after_id is not None:
            if sort == 'oldest' and len(after_values) == 1:
                specs = [(rel_expr, after_values[0], 'asc'), (CatalogueEntity.id, after_id, 'asc')]
            elif sort == 'newest' and len(after_values) == 1:
                specs = [(rel_expr, after_values[0], 'desc'), (CatalogueEntity.id, after_id, 'asc')]
            elif sort == 'title' and len(after_values) == 1:
                specs = [(title_expr, str(after_values[0]), 'asc'), (CatalogueEntity.id, after_id, 'asc')]
            elif sort == 'score' and len(after_values) == 2:
                specs = [(score_expr, float(after_values[0]), 'desc'), (votes_expr, int(after_values[1]), 'desc'), (CatalogueEntity.id, after_id, 'asc')]
            elif len(after_values) == 2:
                specs = [(pop_expr, float(after_values[0]), 'desc'), (votes_expr, int(after_values[1]), 'desc'), (CatalogueEntity.id, after_id, 'asc')]
            else:
                raise InvalidSearchCursor('Invalid search cursor')
            pred = keyset_predicate(specs)
            if pred is not None:
                clauses.append(pred)

        stmt = (
            select(CatalogueEntity, CatalogueIdentity.external_id)
            .options(load_only(
                CatalogueEntity.id, CatalogueEntity.name, CatalogueEntity.kind,
                CatalogueEntity.image_url, CatalogueEntity.attributes,
            ))
            .join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
            .where(*clauses)
        )
        if sort == 'oldest':
            stmt = stmt.order_by(rel_expr.asc().nullslast(), CatalogueEntity.id.asc())
        elif sort == 'newest':
            stmt = stmt.order_by(rel_expr.desc().nullslast(), CatalogueEntity.id.asc())
        elif sort == 'title':
            stmt = stmt.order_by(title_expr.asc(), CatalogueEntity.id.asc())
        elif sort == 'score':
            stmt = stmt.order_by(score_expr.desc(), votes_expr.desc(), CatalogueEntity.id.asc())
        else:
            stmt = stmt.order_by(pop_expr.desc(), votes_expr.desc(), CatalogueEntity.id.asc())

        predicate = {k: v for k, v in filters.items() if k != 'sort'}
        items, seen = [], set()
        batch_size = max(limit * 3, 72)
        raw_rows = (await db.execute(stmt.limit(batch_size + 1))).all()
        last_item: dict | None = None
        last_entity_id: int | None = None
        consumed = 0
        for entity, ext_id in raw_rows[:batch_size]:
            consumed += 1
            if not ext_id.isdigit():
                continue
            tid = int(ext_id)
            if tid in seen:
                continue
            attrs = entity.attributes or {}
            if attrs.get('adult') is True or attrs.get('source_active') is False:
                continue
            genre_ids = list(attrs.get('genre_ids') or [])
            if not genre_ids:
                genre_ids = [
                    g['id'] for g in attrs.get('genres') or []
                    if isinstance(g, dict) and isinstance(g.get('id'), int) and g.get('slug') != 'awards-show'
                ]
            item = {
                'id': tid,
                'poster_path': entity.image_url,
                'popularity': numeric(attrs.get('popularity')) or 0.0,
                'vote_count': int(numeric(attrs.get('vote_count')) or 0),
                'vote_average': numeric(attrs.get('vote_average')),
                'genre_ids': genre_ids,
                'original_language': attrs.get('original_language'),
                'origin_country': _normalize_origin_countries(attrs),
                'production_countries': _normalize_production_countries(attrs),
                'runtime': attrs.get('runtime'),
                'adult': False,
                '_local_catalogue': True,
                'title' if media_type == 'movie' else 'name': entity.name,
                'original_title' if media_type == 'movie' else 'original_name': attrs.get('original_title') or attrs.get('original_name') or entity.name,
                'release_date' if media_type == 'movie' else 'first_air_date': attrs.get('release_date') or attrs.get('first_air_date') or '',
            }
            if not anime_visible(item, show_anime) or wrestling_program(item):
                continue
            if not matches(item, media_type=media_type, **predicate):
                continue
            seen.add(tid)
            items.append(item)
            last_item = item
            last_entity_id = entity.id
            if len(items) >= limit:
                break

        has_more = (len(raw_rows) > batch_size or consumed < min(len(raw_rows), batch_size)) and last_item is not None and last_entity_id is not None
        next_cursor = (
            encode_deep_cursor('sk', scope, _screen_sort_values(sort, last_item), last_entity_id)
            if has_more and last_item is not None and last_entity_id is not None
            else None
        )
        return {'items': items, 'cursor': next_cursor, 'has_more': has_more}

    result = await cached_deep_page(db, 'screen_deep_keyset', (scope, after_values, after_id), _build)
    return result['items'], result['cursor'], result['has_more']

"""Compact trigger-maintained search index (`catalogue_title_search`) reader.

Reads narrow movie/series/game rows directly from the ~45 MB
`catalogue_title_search` projection (per-kind partial GIN indexes, zero
`catalogue_entities` TOAST heap fetches, zero `catalogue_identities` joins).
Automatically detects whether the migration trigger is installed so bare
`Base.metadata.create_all` test fixtures fall back cleanly to `catalogue_entities`.
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import text

from core.game_search import normalized
from core.quick_search_intent import acronym_index_query_key

# Cache availability per (bind_id, search_path) so we check pg_trigger/columns once.
_CTS_AVAILABLE: dict[tuple[int, str], bool] = {}
_CTS_EXTENDED: dict[tuple[int, str], bool] = {}


def clear_cts_cache() -> None:
    _CTS_AVAILABLE.clear()
    _CTS_EXTENDED.clear()


def _escape_like(term: str) -> str:
    return term.replace("!", "!!").replace("%", "!%").replace("_", "!_")


async def cts_available(db) -> bool:
    dialect = getattr(getattr(db, "bind", None), "dialect", None)
    if dialect is not None and dialect.name != "postgresql":
        return False
    bind_id = id(getattr(db, "bind", None))
    schema = await db.scalar(text("SELECT current_schema()")) or "public"
    cache_key = (bind_id, schema)
    cached = _CTS_AVAILABLE.get(cache_key)
    if cached is not None:
        return cached
    present = bool(
        await db.scalar(
            text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_trigger t
                    JOIN pg_class c ON c.oid = t.tgrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE t.tgname = 'trg_cts_entity_sync'
                      AND n.nspname = current_schema()
                      AND NOT t.tgisinternal
                )
                """
            )
        )
    )
    _CTS_AVAILABLE[cache_key] = present
    return present


async def cts_extended_available(db) -> bool:
    """True when mt165 columns (`name_norm`, `quick_weight`, `acronyms`) exist on `catalogue_title_search`."""
    if not await cts_available(db):
        return False
    bind_id = id(getattr(db, "bind", None))
    schema = await db.scalar(text("SELECT current_schema()")) or "public"
    cache_key = (bind_id, schema)
    cached = _CTS_EXTENDED.get(cache_key)
    if cached is not None:
        return cached
    present = bool(
        await db.scalar(
            text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'catalogue_title_search'
                      AND column_name = 'acronyms'
                )
                """
            )
        )
    )
    _CTS_EXTENDED[cache_key] = present
    return present


def _row_to_screen_entity(row):
    attrs = dict(row.card or {})
    attrs["popularity"] = row.rank_weight
    attrs["vote_count"] = row.vote_count
    if row.vote_average is not None:
        attrs["vote_average"] = row.vote_average
    if row.release_date is not None:
        if row.kind == "series":
            attrs.setdefault("first_air_date", row.release_date)
        else:
            attrs.setdefault("release_date", row.release_date)
    if row.runtime is not None:
        attrs["runtime"] = row.runtime
    attrs["adult"] = bool(row.adult)
    attrs["source_active"] = bool(row.source_active)
    entity = SimpleNamespace(
        id=row.entity_id,
        kind=row.kind,
        name=row.name,
        image_url=row.image_url,
        attributes=attrs,
    )
    ids: dict[str, str] = {}
    if row.tmdb_id is not None:
        ids[f"tmdb.{row.kind}"] = str(row.tmdb_id)
    if row.tvdb_id is not None:
        ids[f"tvdb.{row.kind}"] = str(row.tvdb_id)
    return entity, ids


def _row_to_game_entity(row):
    attrs = dict(row.card or {})
    attrs.setdefault("rating_count", int(row.rank_weight or 0))
    attrs.setdefault("hypes", int(row.hypes or 0))
    if row.vote_average is not None:
        attrs.setdefault("total_rating", row.vote_average)
    if row.release_date is not None:
        attrs.setdefault("release_date", row.release_date)
    if row.game_class is not None:
        attrs.setdefault("game_class", row.game_class)
    attrs["adult"] = bool(row.adult)
    attrs["source_active"] = bool(row.source_active)
    attrs["igdb_deleted"] = bool(row.igdb_deleted)
    attrs["mobile_only"] = bool(row.mobile_only)
    entity = SimpleNamespace(
        id=row.entity_id,
        kind="game",
        name=row.name,
        image_url=row.image_url,
        attributes=attrs,
    )
    return entity, str(row.igdb_id)


async def fetch_screen_candidates_fast(
    db,
    q: str,
    kinds: list[str],
    *,
    branch_limit: int,
    sql_filters: dict | None = None,
) -> tuple[list[tuple[SimpleNamespace, dict[str, str]]], bool]:
    """Single-query indexed search over compact `catalogue_title_search`."""
    q_clean = q.strip()
    q_lower = q_clean.lower()
    like_pat = f"%{_escape_like(q_lower)}%"
    flt = sql_filters or {}

    exact_limit = max(100, branch_limit // 2)
    orig_limit = max(100, branch_limit // 2)
    alias_limit = max(100, branch_limit // 2)

    params: dict = {
        "q_clean": q_clean,
        "q_lower": q_lower,
        "like_pat": like_pat,
        "exact_limit": exact_limit,
        "branch_limit": branch_limit,
        "orig_limit": orig_limit,
        "alias_limit": alias_limit,
    }

    base_clauses = ["adult IS FALSE", "source_active IS TRUE", "(tmdb_id IS NOT NULL OR tvdb_id IS NOT NULL)"]
    min_rt = int(flt.get("min_runtime") or 0)
    if min_rt > 0:
        params["min_rt"] = min_rt
        base_clauses.append("(kind <> 'movie' OR runtime IS NULL OR runtime = 0 OR runtime >= :min_rt)")
    min_score = float(flt.get("min_score") or 0.0)
    if min_score > 0:
        params["min_score"] = min_score
        base_clauses.append("COALESCE(vote_average, 0) >= :min_score")
    start = flt.get("start")
    end = flt.get("end")
    if start or end:
        base_clauses.append("release_date IS NOT NULL")
        if start:
            params["start_date"] = start[:10]
            base_clauses.append("left(release_date, 10) >= :start_date")
        if end:
            params["end_date"] = end[:10]
            base_clauses.append("left(release_date, 10) <= :end_date")
    int_genres = [int(g) for g in (flt.get("genres") or ()) if isinstance(g, int)]
    if int_genres:
        params["req_genres"] = int_genres
        base_clauses.append("genre_ids && CAST(:req_genres AS integer[])")

    exact_where = " AND ".join(base_clauses)

    broad_clauses = list(base_clauses)
    min_pop = float(flt.get("min_popularity") or 0.0)
    min_votes = int(flt.get("min_votes") or 0)
    if min_pop > 0 or min_votes > 0:
        eng = []
        if min_pop > 0:
            params["min_pop"] = min_pop
            eng.append("rank_weight >= :min_pop")
        if min_votes > 0:
            params["min_votes"] = min_votes
            eng.append("vote_count >= :min_votes")
        broad_clauses.append("(" + " OR ".join(eng) + ")")
    broad_where = " AND ".join(broad_clauses)

    cols = (
        "entity_id, kind, name, image_url, tmdb_id, tvdb_id, rank_weight, "
        "vote_count, vote_average, release_date, runtime, adult, source_active, card"
    )
    use_pairs = len(q_clean) >= 2
    pair_cond_name = (
        "anylist_title_pairs(name) @> anylist_title_pairs(:q_clean) AND name_lower LIKE :like_pat ESCAPE '!'"
        if use_pairs else "name_lower LIKE :like_pat ESCAPE '!'"
    )
    pair_cond_orig = (
        "orig_name IS NOT NULL AND anylist_title_pairs(orig_name) @> anylist_title_pairs(:q_clean) AND orig_lower LIKE :like_pat ESCAPE '!'"
        if use_pairs else "orig_lower LIKE :like_pat ESCAPE '!'"
    )
    pair_cond_alias = (
        "aliases_text IS NOT NULL AND anylist_title_pairs(aliases_text) @> anylist_title_pairs(:q_clean) AND lower(aliases_text) LIKE :like_pat ESCAPE '!'"
        if use_pairs else "aliases_text IS NOT NULL AND lower(aliases_text) LIKE :like_pat ESCAPE '!'"
    )

    branches = []
    for k in kinds:
        k_lit = "'movie'" if k == "movie" else "'series'"
        # Branch 1: Exact name (uses ix_cts_kind_lower)
        branches.append(
            f"(SELECT 1 AS _b, {cols} FROM catalogue_title_search WHERE kind = {k_lit} AND name_lower = :q_lower AND {exact_where} LIMIT :exact_limit)"
        )
        # Branch 2: Exact original name (uses ix_cts_screen_orig_lower)
        branches.append(
            f"(SELECT 2 AS _b, {cols} FROM catalogue_title_search WHERE kind = {k_lit} AND orig_lower = :q_lower AND {exact_where} LIMIT :exact_limit)"
        )
        # Branch 3: Exact alias (uses ix_cts_screen_aliases_pairs)
        branches.append(
            f"(SELECT 3 AS _b, {cols} FROM catalogue_title_search WHERE kind = {k_lit} AND {pair_cond_alias} "
            f"AND EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(card->'aliases') = 'array' THEN card->'aliases' ELSE '[]'::jsonb END) a "
            f"WHERE lower(COALESCE(a->>'name', trim(both '\"' from a::text))) = :q_lower) "
            f"AND {exact_where} LIMIT :exact_limit)"
        )
        # Branch 4: Per-kind pair index on name (ix_cts_movie_pairs / ix_cts_series_pairs)
        branches.append(
            f"(SELECT 4 AS _b, {cols} FROM catalogue_title_search WHERE kind = {k_lit} AND {pair_cond_name} AND {broad_where} ORDER BY rank_weight DESC, entity_id ASC LIMIT :branch_limit)"
        )
        # Branch 5: Per-kind pair index on orig_name (ix_cts_screen_orig_pairs)
        branches.append(
            f"(SELECT 5 AS _b, {cols} FROM catalogue_title_search WHERE kind = {k_lit} AND {pair_cond_orig} AND {broad_where} ORDER BY rank_weight DESC, entity_id ASC LIMIT :orig_limit)"
        )
        # Branch 6: Per-kind pair index on aliases (ix_cts_screen_aliases_pairs)
        branches.append(
            f"(SELECT 6 AS _b, {cols} FROM catalogue_title_search WHERE kind = {k_lit} AND {pair_cond_alias} AND {broad_where} ORDER BY rank_weight DESC, entity_id ASC LIMIT :alias_limit)"
        )

    acr_key = acronym_index_query_key(q_clean)
    if acr_key and await cts_extended_available(db):
        params["acr_key"] = "{" + acr_key + "}"
        for k in kinds:
            k_lit = "'movie'" if k == "movie" else "'series'"
            branches.append(
                f"(SELECT 7 AS _b, {cols} FROM catalogue_title_search "
                f"WHERE kind = {k_lit} AND acronyms @> CAST(:acr_key AS text[]) AND {exact_where} "
                f"ORDER BY quick_weight DESC, entity_id ASC LIMIT 30)"
            )

    sql = " UNION ALL ".join(branches)
    rows = (await db.execute(text(sql), params)).all()

    branch_counts: dict[tuple[int, str], int] = {}
    by_id: dict[int, tuple[SimpleNamespace, dict[str, str]]] = {}
    for row in rows:
        bkey = (row._b, row.kind)
        branch_counts[bkey] = branch_counts.get(bkey, 0) + 1
        if row.entity_id not in by_id:
            by_id[row.entity_id] = _row_to_screen_entity(row)

    limits_by_branch = {
        1: exact_limit, 2: exact_limit, 3: exact_limit,
        4: branch_limit, 5: orig_limit, 6: alias_limit, 7: 30,
    }
    saturated = any(cnt >= limits_by_branch[b] for (b, _), cnt in branch_counts.items())
    return list(by_id.values()), saturated


async def fetch_game_text_fast(
    db,
    term: str,
    *,
    is_broader: bool = False,
) -> list[tuple[SimpleNamespace, str]]:
    """Single-query indexed game text search over compact `catalogue_title_search`."""
    q_clean = term.strip()
    q_lower = q_clean.lower()
    q_tokens = [tok for tok in normalized(q_clean).split() if len(tok) >= 2]

    trgm_patterns: list[str] = []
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
    patterns = list(dict.fromkeys(v.lower() for v in trgm_patterns))[:2]

    cols = (
        "entity_id, name, image_url, igdb_id, rank_weight, hypes, vote_average, "
        "release_date, game_class, adult, source_active, igdb_deleted, mobile_only, card"
    )
    params: dict = {"q_lower": q_lower, "q_clean": q_clean}
    branches: list[str] = []

    if not is_broader:
        branches.append(
            f"(SELECT 1 AS _b, {cols} FROM catalogue_title_search "
            f"WHERE kind = 'game' AND igdb_id IS NOT NULL AND name_lower = :q_lower LIMIT 100)"
        )

    for idx, pat in enumerate(patterns):
        params[f"pat_raw_{idx}"] = pat
        params[f"pat_{idx}"] = f"%{_escape_like(pat)}%"
        if len(pat) >= 2:
            cond = f"anylist_title_pairs(name) @> anylist_title_pairs(:pat_raw_{idx}) AND name_lower LIKE :pat_{idx} ESCAPE '!'"
        else:
            cond = f"name_lower LIKE :pat_{idx} ESCAPE '!'"
        branches.append(
            f"(SELECT {2 + idx} AS _b, {cols} FROM catalogue_title_search "
            f"WHERE kind = 'game' AND igdb_id IS NOT NULL AND {cond} "
            f"ORDER BY rank_weight DESC, entity_id ASC LIMIT 400)"
        )

    params["alias_pat"] = f"%{_escape_like(q_lower)}%"
    if len(q_clean) >= 2:
        alias_cond = "aliases_text IS NOT NULL AND anylist_title_pairs(aliases_text) @> anylist_title_pairs(:q_clean) AND lower(aliases_text) LIKE :alias_pat ESCAPE '!'"
    else:
        alias_cond = "aliases_text IS NOT NULL AND lower(aliases_text) LIKE :alias_pat ESCAPE '!'"
    branches.append(
        f"(SELECT 9 AS _b, {cols} FROM catalogue_title_search "
        f"WHERE kind = 'game' AND igdb_id IS NOT NULL AND {alias_cond} "
        f"ORDER BY rank_weight DESC, entity_id ASC LIMIT 200)"
    )

    acr_key = acronym_index_query_key(q_clean)
    if acr_key and not is_broader and await cts_extended_available(db):
        params["acr_key"] = "{" + acr_key + "}"
        branches.append(
            f"(SELECT 10 AS _b, {cols} FROM catalogue_title_search "
            f"WHERE kind = 'game' AND igdb_id IS NOT NULL AND acronyms @> CAST(:acr_key AS text[]) "
            f"ORDER BY quick_weight DESC, entity_id ASC LIMIT 30)"
        )

    sql = " UNION ALL ".join(branches)
    rows = (await db.execute(text(sql), params)).all()

    seen: set[int] = set()
    results: list[tuple[SimpleNamespace, str]] = []
    rows_sorted = sorted(rows, key=lambda r: (r._b, -(r.rank_weight or 0), -(r.hypes or 0), r.entity_id))
    for row in rows_sorted:
        if row.entity_id in seen:
            continue
        seen.add(row.entity_id)
        results.append(_row_to_game_entity(row))
    return results


async def fetch_quick_titles_cts(
    db,
    term: str,
    kinds: tuple[str, ...],
    *,
    equivalents: list[str] | None = None,
) -> list[SimpleNamespace]:
    """Fast compact quick-search preview directly against `catalogue_title_search`."""
    from core.local_contributor_search import prefix_bounds

    extended = await cts_extended_available(db)
    value, upper = prefix_bounds(term)
    size = min(5, len(value))
    weight_col = "quick_weight" if extended else "rank_weight"
    cols = (
        "entity_id, kind, name, image_url, tmdb_id, igdb_id, rank_weight, "
        "hypes, vote_count, vote_average, release_date, runtime, game_class, "
        "adult, source_active, igdb_deleted, mobile_only, card"
    )
    params: dict = {"term": value, "upper": upper}
    branches: list[str] = []

    if equivalents:
        params["names"] = sorted(equivalents)
        for kind in kinds:
            k_lit = "'game'" if kind == "game" else ("'movie'" if kind == "movie" else "'series'")
            id_cond = "igdb_id IS NOT NULL" if kind == "game" else "tmdb_id IS NOT NULL"
            branches.append(
                f"(SELECT {cols} FROM catalogue_title_search "
                f"WHERE kind = {k_lit} AND {id_cond} AND name_lower = ANY(CAST(:names AS text[])) "
                f"ORDER BY {weight_col} DESC, entity_id LIMIT 6)"
            )
    else:
        norm_val = normalized(term)
        for strip_prefix in ("the ", "a ", "an "):
            if norm_val.startswith(strip_prefix):
                norm_val = norm_val[len(strip_prefix):]
                break
        norm_upper = prefix_bounds(norm_val)[1] if norm_val else upper
        params["norm_term"] = norm_val
        params["norm_upper"] = norm_upper
        acr_key = acronym_index_query_key(term) if extended else None
        if acr_key:
            params["acr_key"] = "{" + acr_key + "}"

        for kind in kinds:
            k_lit = "'game'" if kind == "game" else ("'movie'" if kind == "movie" else "'series'")
            id_cond = "igdb_id IS NOT NULL" if kind == "game" else "tmdb_id IS NOT NULL"
            # Exact lower match
            branches.append(
                f"(SELECT {cols} FROM catalogue_title_search "
                f"WHERE kind = {k_lit} AND {id_cond} AND name_lower = :term "
                f"ORDER BY {weight_col} DESC, entity_id LIMIT 2)"
            )
            # Prefix lower match (uses ix_cts_quick_2/3/4 or ix_cts_name_lower_pattern)
            if extended and size <= 4:
                pred = f"left(name_lower, {size}) = :term"
            else:
                pred = "name_lower ~>=~ :term AND name_lower ~<~ :upper"
            branches.append(
                f"(SELECT {cols} FROM catalogue_title_search "
                f"WHERE kind = {k_lit} AND {id_cond} AND {pred} "
                f"ORDER BY {weight_col} DESC, entity_id LIMIT 6)"
            )
            # Article-stripped normalized prefix match ("matrix" -> "The Matrix", "witcher" -> "The Witcher 3")
            if extended and norm_val and len(norm_val) >= 3:
                if len(norm_val) == 3:
                    norm_pred = "left(name_norm, 3) = :norm_term"
                elif len(norm_val) == 4:
                    norm_pred = "left(name_norm, 4) = :norm_term"
                else:
                    norm_pred = "name_norm ~>=~ :norm_term AND name_norm ~<~ :norm_upper"
                branches.append(
                    f"(SELECT {cols} FROM catalogue_title_search "
                    f"WHERE kind = {k_lit} AND {id_cond} AND {norm_pred} "
                    f"ORDER BY {weight_col} DESC, entity_id LIMIT 6)"
                )
            # Safe acronym lookup ("gta 6", "rdr2", "bg3", "tlou", "lotr", "got", "ff7")
            if acr_key:
                branches.append(
                    f"(SELECT {cols} FROM catalogue_title_search "
                    f"WHERE kind = {k_lit} AND {id_cond} AND acronyms @> CAST(:acr_key AS text[]) "
                    f"ORDER BY {weight_col} DESC, entity_id LIMIT 6)"
                )

    if not branches:
        return []
    rows = (await db.execute(text(" UNION ALL ".join(branches)), params)).all()
    seen: set[int] = set()
    out: list[SimpleNamespace] = []
    for row in rows:
        if row.entity_id in seen:
            continue
        seen.add(row.entity_id)
        if row.kind == "game":
            entity, native = _row_to_game_entity(row)
        else:
            entity, ids = _row_to_screen_entity(row)
            native = ids.get(f"tmdb.{row.kind}", "")
        out.append(
            SimpleNamespace(
                id=entity.id,
                kind=entity.kind,
                name=entity.name,
                image_url=entity.image_url,
                attributes=entity.attributes,
                native=native,
            )
        )
    return out

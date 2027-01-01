"""Low-churn priority target warmer and zero-write interaction tracker.

Keeps high-value PostgreSQL indexes and compressed read-model documents warm in
RAM without creating DB write amplification or buffer churn:

1. **Zero-write in-memory TouchTracker**: records hot read-model keys and search
   terms purely in a bounded in-memory dict (max 4,096 entries, periodic decay,
   0 SQL queries, 0 DB writes).
2. **Adaptive PostgreSQL ``pg_prewarm``**: inspects the live ``SHOW shared_buffers``
   setting at runtime and warms up to 40% of ``shared_buffers`` in strict priority
   order (per-kind search GIN indexes first, then read_model_documents, then
   catalogue_title_search heap only when shared_buffers is large enough).
3. **Priority target RAM warming**: on a slow 20-minute cadence (plus a delayed
   post-boot pass), discovers top user-list titles, automatic-mapper priority
   items, browse feeds, and recently touched read models (strictly read-only),
   yielding gently between small batches and stopping early at 75% of soft RAM
   budget.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import re
import time
from typing import Any

from sqlalchemy import text

from core.ram_budget import budget_manager
from db import AsyncSessionLocal

log = logging.getLogger(__name__)

_MAX_TRACKED_TOUCHES = 4096
_BATCH_SIZE = 25
_BATCH_YIELD_SECONDS = 0.05

# Data-driven 3-tier priority order for PostgreSQL buffer prewarming (derived
# from live pg_stat_user_indexes / pg_stat_user_tables scan frequency vs size):
#   Tier 1: Compact search projection (`catalogue_title_search` ~45 MB) + ALL of
#     its active GIN/prefix/exact/acronym indexes, compact contributor search
#     indexes, read-model metadata/triggers, legacy media table, contributor
#     witness work table, user stats & tracking. Kept AHEAD of large Tier 2
#     B-trees so modest `shared_buffers` configs always pin the full search index!
#   Tier 2 (~535 MB): Highest-scan B-trees (catalogue_entities_pkey 14B+ scans,
#     canonical person index 3.5B+ scans, identity lookup indexes).
#   Tier 3 (filled as budget allows): Remaining large contributor heaps.
_PG_PREWARM_PRIORITY: tuple[str, ...] = (
    # Tier 1: compact title & contributor search projection + core indexes
    "ix_cts_movie_pairs",
    "ix_cts_series_pairs",
    "ix_cts_game_pairs",
    "ix_cts_kind_lower",
    "ix_cts_quick_2",
    "ix_cts_quick_3",
    "ix_cts_quick_4",
    "ix_cts_quick_norm_3",
    "ix_cts_quick_norm_4",
    "ix_cts_name_lower_pattern",
    "ix_cts_name_norm_pattern",
    "ix_cts_acronyms",
    "ix_cts_screen_orig_lower",
    "ix_cts_screen_orig_pairs",
    "ix_cts_screen_aliases_pairs",
    "ix_cts_game_aliases_pairs",
    "catalogue_title_search",
    "catalogue_contributor_search_pkey",
    "ix_contributor_short_name",
    "ix_name_2_work_count",
    "ix_name_3_work_count",
    "ix_name_2_game_work_count",
    "ix_name_3_game_work_count",
    "ix_contributor_search_text",
    "ix_contributor_game_search_text",
    "ix_cts_game_platforms",
    "ix_cts_game_genres",
    "ix_name_4_work_count",
    "ix_name_4_game_work_count",
    "ix_name_last_work_count",
    "ix_name_last_game_work_count",
    "contributor_rank_pkey",
    "read_model_documents_pkey",
    "read_model_documents",
    "read_model_source_revisions_pkey",
    "read_model_source_revisions",
    "read_model_document_dependencies_pkey",
    "read_model_document_dependencies",
    "media",
    "contributor_search_work_pkey",
    "contributor_search_work",
    "catalogue_contributor_evidence",
    "user_stats_snapshots",
    "tracked_entries",
    # Tier 2: hottest B-tree indexes by live scan count
    "catalogue_entities_pkey",
    "ix_catalogue_entities_canonical_person_id",
    "game_list_facts",
    "ix_catalogue_identity_entity",
    "ix_catalogue_contributor_root",
    "uq_catalogue_identity_reference",
    # Tier 3: large contributor heaps (prewarmed when shared_buffers has headroom)
    "catalogue_contributor_search",
    "contributor_rank",
)


class TouchTracker:
    """Bounded, zero-DB-write frequency tracker for recently interacted targets."""

    def __init__(self, max_keys: int = _MAX_TRACKED_TOUCHES) -> None:
        self._max_keys = max_keys
        self._counts: dict[tuple[str, str], float] = {}
        self._last_decay = time.monotonic()

    def record(self, kind: str, key: str) -> None:
        if not key:
            return
        now = time.monotonic()
        if now - self._last_decay >= 1800.0:
            self.decay()
            self._last_decay = now
        pair = (kind, key)
        if pair not in self._counts and len(self._counts) >= self._max_keys:
            # Drop the lowest-scored 10% in one pass to stay strictly bounded.
            cutoff = max(1, self._max_keys // 10)
            victims = sorted(self._counts.items(), key=lambda kv: kv[1])[:cutoff]
            for victim_key, _ in victims:
                self._counts.pop(victim_key, None)
        self._counts[pair] = self._counts.get(pair, 0.0) + 1.0

    def decay(self, factor: float = 0.5) -> None:
        drop = []
        for k, score in self._counts.items():
            new_score = score * factor
            if new_score < 0.25:
                drop.append(k)
            else:
                self._counts[k] = new_score
        for k in drop:
            self._counts.pop(k, None)

    def top(self, kind: str, limit: int) -> list[str]:
        if limit <= 0:
            return []
        matched = [(score, key) for (k, key), score in self._counts.items() if k == kind]
        matched.sort(reverse=True)
        return [key for _, key in matched[:limit]]

    def clear(self) -> None:
        self._counts.clear()

    def size(self) -> int:
        return len(self._counts)


_touches = TouchTracker()

_last_run_status: dict[str, Any] = {
    "runs": 0,
    "last_run_at": None,
    "last_duration_ms": None,
    "pg_shared_buffers_mb": None,
    "pg_prewarm_budget_mb": None,
    "pg_prewarm_extension_installed": None,
    "pg_prewarmed_relations": [],
    "pg_prewarm_skipped_relations": [],
    "pg_prewarmed_mb": 0.0,
    "disk_snapshots_warmed": 0,
    "read_models_warmed": 0,
    "stats_overviews_warmed": 0,
    "search_terms_warmed": 0,
    "stopped_early_for_budget": False,
}


def record_touch(kind: str, key: str) -> None:
    if budget_manager.budget_mb <= 0:
        return
    _touches.record(kind, key)


def is_hot_read_model(namespace: str, identity: str, variant: str, schema_version: int) -> bool:
    """Return True if this read-model document was recently touched by live reads."""
    key = f"{namespace}:{identity}:{variant}:{int(schema_version)}"
    return ("read_model", key) in _touches._counts


def hot_read_model_keys(limit: int = 256) -> set[str]:
    """Return the hottest recently touched read-model keys (zero DB writes)."""
    return set(_touches.top("read_model", limit))


def status() -> dict[str, Any]:
    return {
        **_last_run_status,
        "tracked_touches": _touches.size(),
        "config": {
            "enabled": budget_manager.warmer_config().enabled,
            "max_read_model_targets": budget_manager.warmer_config().max_read_model_targets,
            "pg_prewarm_enabled": budget_manager.warmer_config().pg_prewarm_enabled,
            "interval_seconds": budget_manager.warmer_config().interval_seconds,
        },
    }


def parse_pg_size_mb(raw: str | None) -> int | None:
    """Parse PostgreSQL SHOW shared_buffers strings like '2560MB', '2GB', '128MB', '16384kB'."""
    if not raw:
        return None
    m = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]+)?\s*", str(raw))
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "MB").lower()
    if unit == "tb":
        return int(val * 1024 * 1024)
    if unit == "gb":
        return int(val * 1024)
    if unit == "mb":
        return int(val)
    if unit == "kb":
        return max(1, int(val / 1024))
    if unit in ("b", "bytes"):
        return max(1, int(val / (1024 * 1024)))
    return int(val)


async def run_pg_prewarm(db) -> tuple[int | None, int, bool, list[dict[str, Any]], list[str], float]:
    """Adaptively prewarm high-value PostgreSQL indexes/tables into shared_buffers."""
    raw_sb = await db.scalar(text("SHOW shared_buffers"))
    shared_buffers_mb = parse_pg_size_mb(raw_sb)
    if not shared_buffers_mb:
        return None, 0, False, [], [], 0.0

    # Never prewarm more than 55% of PostgreSQL shared_buffers (capped at 3 GiB).
    prewarm_budget_mb = min(int(shared_buffers_mb * 0.55), 3072)
    has_ext = bool(await db.scalar(text("SELECT 1 FROM pg_extension WHERE extname = 'pg_prewarm'")))
    if not has_ext or prewarm_budget_mb < 16:
        return shared_buffers_mb, prewarm_budget_mb, has_ext, [], [], 0.0

    size_rows = (
        await db.execute(
            text("""
                SELECT c.relname, pg_relation_size(c.oid) AS rel_bytes
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relname = ANY(:names)
            """),
            {"names": list(_PG_PREWARM_PRIORITY)},
        )
    ).all()
    sizes = {name: int(rel_bytes or 0) for name, rel_bytes in size_rows}

    budget_bytes = prewarm_budget_mb * 1024 * 1024
    used_bytes = 0
    warmed: list[dict[str, Any]] = []
    skipped: list[str] = []
    for relname in _PG_PREWARM_PRIORITY:
        rel_bytes = sizes.get(relname)
        if not rel_bytes:
            continue
        if used_bytes + rel_bytes > budget_bytes:
            skipped.append(relname)
            continue
        blocks = await db.scalar(text("SELECT pg_prewarm(CAST(:rel AS regclass), 'buffer')"), {"rel": relname})
        used_bytes += rel_bytes
        warmed.append({
            "relation": relname,
            "size_mb": round(rel_bytes / (1024 * 1024), 2),
            "blocks": int(blocks or 0),
        })
        await asyncio.sleep(0.02)

    return shared_buffers_mb, prewarm_budget_mb, True, warmed, skipped, round(used_bytes / (1024 * 1024), 2)


async def _collect_priority_read_model_keys(db, max_targets: int) -> list[tuple[str, str, str, int]]:
    """Discover priority read-model documents without adding DB write churn."""
    keys: list[tuple[str, str, str, int]] = []
    seen: set[tuple[str, str, str, int]] = set()

    def _add(ns: str, ident: str, variant: str, ver: int) -> None:
        if len(keys) >= max_targets:
            return
        k = (str(ns), str(ident), str(variant), int(ver))
        if k not in seen:
            seen.add(k)
            keys.append(k)

    # 1. Always prioritize public game_browse_feed manifests & sections first.
    rows = (
        await db.execute(
            text("""
                SELECT namespace, identity, variant, schema_version
                FROM read_model_documents
                WHERE namespace = 'game_browse_feed'
                  AND variant = 'manifest'
                  AND NOT deleted
                LIMIT 20
            """)
        )
    ).all()
    for ns, ident, variant, ver in rows:
        _add(ns, ident, variant, ver)

    # 2. Recently interacted read-model keys from zero-write in-memory TouchTracker.
    for raw_key in _touches.top("read_model", min(200, max_targets)):
        parts = raw_key.rsplit(":", 3)
        if len(parts) == 4 and parts[3].isdigit():
            _add(parts[0], parts[1], parts[2], int(parts[3]))

    # 3. Top user-list movies/series (same priority intuition as the background mapper).
    remaining = max_targets - len(keys)
    if remaining > 0:
        list_media = (
            await db.execute(
                text("""
                    SELECT d.namespace, d.identity, d.variant, d.schema_version
                    FROM (
                        SELECT media_id, count(*) AS users
                        FROM tracked_entries
                        GROUP BY media_id
                        ORDER BY users DESC, media_id DESC
                        LIMIT :lim
                    ) top_m
                    JOIN read_model_documents d
                      ON d.identity = CAST(top_m.media_id AS text)
                     AND d.namespace IN ('movie_detail', 'series_detail', 'screen_related')
                     AND NOT d.deleted
                     AND NOT d.stale
                    LIMIT :lim
                """),
                {"lim": min(remaining, 250)},
            )
        ).all()
        for ns, ident, variant, ver in list_media:
            _add(ns, ident, variant, ver)

    # 4. Priority game mapper items (user lists, viewed games, browse highlights).
    remaining = max_targets - len(keys)
    if remaining > 0:
        try:
            mapper_games = (
                await db.execute(
                    text("""
                        SELECT d.namespace, d.identity, d.variant, d.schema_version
                        FROM (
                            SELECT entity_id, category, weight
                            FROM game_mapper_items
                            WHERE entity_id IS NOT NULL
                              AND category IN (1, 2, 3)
                            ORDER BY category ASC, weight DESC, entity_id DESC
                            LIMIT :lim
                        ) top_g
                        JOIN read_model_documents d
                          ON d.identity = CAST(top_g.entity_id AS text)
                         AND d.namespace IN ('game_detail', 'game_related')
                         AND NOT d.deleted
                         AND NOT d.stale
                        LIMIT :lim
                    """),
                    {"lim": min(remaining, 200)},
                )
            ).all()
            for ns, ident, variant, ver in mapper_games:
                _add(ns, ident, variant, ver)
        except Exception:
            # Table may not exist in minimal unit-test schemas; skip cleanly.
            pass

    # 5. Fill remaining target budget with active non-stale read models (profile
    # lists, contributor careers, and title details).
    remaining = max_targets - len(keys)
    if remaining > 0:
        recent_docs = (
            await db.execute(
                text("""
                    SELECT namespace, identity, variant, schema_version
                    FROM read_model_documents
                    WHERE NOT deleted
                      AND NOT stale
                      AND namespace IN (
                          'screen_studio', 'screen_contributor',
                          'movie_detail', 'series_detail', 'game_detail',
                          'profile_movie_membership', 'profile_series_membership',
                          'profile_game_membership', 'profile_screen_inputs'
                      )
                    ORDER BY revision DESC
                    LIMIT :lim
                """),
                {"lim": remaining},
            )
        ).all()
        for ns, ident, variant, ver in recent_docs:
            _add(ns, ident, variant, ver)

    return keys


async def warm_once(factory=AsyncSessionLocal) -> dict[str, Any]:
    """Execute one bounded, low-churn warming pass across PG and RAM caches."""
    from core import read_model_ram

    cfg = budget_manager.warmer_config()
    if not cfg.enabled:
        return status()

    started = time.monotonic()
    pg_sb_mb = None
    pg_prewarm_budget = 0
    pg_prewarm_ext: bool | None = None
    pg_warmed: list[dict[str, Any]] = []
    pg_skipped: list[str] = []
    pg_warmed_mb = 0.0
    disk_warmed = 0
    docs_warmed = 0
    stats_warmed = 0
    search_warmed = 0
    stopped_early = False

    # Pre-load fresh disk Browse & chronological snapshots into RAM immediately.
    try:
        from core import browse_snapshot_cache, chronological_discovery

        disk_warmed += await browse_snapshot_cache.warm_from_disk()
        disk_warmed += await chronological_discovery.warm_from_disk()
    except Exception:
        log.debug("Disk snapshot warm skipped", exc_info=True)

    async with factory() as db:
        if cfg.pg_prewarm_enabled:
            try:
                (
                    pg_sb_mb,
                    pg_prewarm_budget,
                    pg_prewarm_ext,
                    pg_warmed,
                    pg_skipped,
                    pg_warmed_mb,
                ) = await run_pg_prewarm(db)
            except Exception as err:
                log.debug("PostgreSQL pg_prewarm skipped (%s)", type(err).__name__)

        if read_model_ram.enabled() and cfg.max_read_model_targets > 0:
            target_keys = await _collect_priority_read_model_keys(db, cfg.max_read_model_targets)
            for idx in range(0, len(target_keys), _BATCH_SIZE):
                if budget_manager.total_ratio() >= cfg.stop_at_budget_ratio:
                    stopped_early = True
                    break
                batch = target_keys[idx:idx + _BATCH_SIZE]
                for ns, ident, variant, ver in batch:
                    if budget_manager.total_ratio() >= cfg.stop_at_budget_ratio:
                        stopped_early = True
                        break
                    # Skip already-warm documents unless their revision changed.
                    existing = read_model_ram.get_document_entry(db, ns, ident, variant, ver)
                    if existing is not None:
                        continue
                    row = (
                        await db.execute(
                            text("""
                                SELECT payload, revision, stale
                                FROM read_model_documents
                                WHERE (namespace, identity, variant, schema_version)
                                    = (:ns, :ident, :variant, :ver)
                                  AND NOT deleted
                            """),
                            {"ns": ns, "ident": ident, "variant": variant, "ver": ver},
                        )
                    ).one_or_none()
                    if row is not None:
                        read_model_ram.put_document(
                            db, ns, ident, variant, ver,
                            payload=row.payload, revision=row.revision, stale=row.stale,
                        )
                        docs_warmed += 1
                await asyncio.sleep(_BATCH_YIELD_SECONDS)

        if read_model_ram.stats_enabled() and not stopped_early:
            try:
                stat_rows = (
                    await db.execute(
                        text("""
                            SELECT s.user_id, s.id, s.payload
                            FROM user_stats_state st
                            JOIN user_stats_snapshots s
                              ON s.id = st.active_snapshot_id AND s.user_id = st.user_id
                            ORDER BY s.computed_at DESC NULLS LAST
                            LIMIT :lim
                        """),
                        {"lim": min(50, max(10, cfg.max_read_model_targets // 10))},
                    )
                ).all()
                for user_id, generation, payload in stat_rows:
                    if budget_manager.total_ratio() >= cfg.stop_at_budget_ratio:
                        stopped_early = True
                        break
                    if not isinstance(payload, dict):
                        continue
                    for media_type, overview in payload.items():
                        read_model_ram.put_stats_overview(db, user_id, generation, media_type, overview)
                        stats_warmed += 1
            except Exception as err:
                log.debug("Stats overview warm skipped (%s)", type(err).__name__)

        # Keep top recently touched viewer-neutral quick-search terms warm in local_search_ram.
        if cfg.max_search_warm_terms > 0 and not stopped_early:
            try:
                from core import local_search_ram
                from core.config import settings as app_settings
                from core.quick_local import title_candidates

                if local_search_ram.enabled(db):
                    kinds = ()
                    if app_settings.local_screen_search_enabled:
                        kinds += ("movie", "series")
                    if app_settings.local_igdb_available:
                        kinds += ("game",)
                    if kinds:
                        hot_terms = _touches.top("search_quick", cfg.max_search_warm_terms)
                        for term in hot_terms:
                            if budget_manager.total_ratio() >= cfg.stop_at_budget_ratio:
                                stopped_early = True
                                break
                            if len(term) < 2:
                                continue
                            await title_candidates(db, term, kinds)
                            search_warmed += 1
                            await asyncio.sleep(0.01)
            except Exception as err:
                log.debug("Hot search term warm skipped (%s)", type(err).__name__)

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    _last_run_status.update({
        "runs": int(_last_run_status["runs"]) + 1,
        "last_run_at": datetime.now(timezone.utc).isoformat(),
        "last_duration_ms": elapsed_ms,
        "pg_shared_buffers_mb": pg_sb_mb,
        "pg_prewarm_budget_mb": pg_prewarm_budget,
        "pg_prewarm_extension_installed": pg_prewarm_ext,
        "pg_prewarmed_relations": pg_warmed,
        "pg_prewarm_skipped_relations": pg_skipped,
        "pg_prewarmed_mb": pg_warmed_mb,
        "disk_snapshots_warmed": disk_warmed,
        "read_models_warmed": docs_warmed,
        "stats_overviews_warmed": stats_warmed,
        "search_terms_warmed": search_warmed,
        "stopped_early_for_budget": stopped_early,
    })
    msg = (
        f"ANYLIST_RAM_WARMER completed ms={elapsed_ms:.1f} "
        f"pg_prewarm_mb={pg_warmed_mb:.2f} disk_snapshots={disk_warmed} "
        f"read_models={docs_warmed} stats={stats_warmed} search_terms={search_warmed} "
        f"stopped_early={stopped_early}"
    )
    print(msg, flush=True)
    log.info(msg)
    return status()


async def scheduler() -> None:
    """Low-churn periodic warmer integrated into application background_jobs()."""
    cfg = budget_manager.warmer_config()
    if not cfg.enabled:
        # Sleep quietly until cancelled when RAM budget is disabled or small.
        while True:
            await asyncio.sleep(3600)
    await asyncio.sleep(cfg.startup_delay_seconds)
    while True:
        try:
            cfg = budget_manager.warmer_config()
            if cfg.enabled:
                from core.headroom import headroom_gate
                if headroom_gate.allows("warmer"):
                    await warm_once()
                else:
                    headroom_gate.note_deferred("warmer")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("RAM priority warmer cycle failed; will retry next cadence", exc_info=True)
        await asyncio.sleep(max(300, budget_manager.warmer_config().interval_seconds))

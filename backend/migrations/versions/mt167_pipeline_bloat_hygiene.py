"""Tune autovacuum for churn tables and record the zero-scan index audit.

The audit was performed against backend query paths and migrations. None of the
eight reported zero-scan indexes is obsolete at this time.

* ix_cts_quick_norm_4 backs the four-character normalized quick-search branch.
* ix_game_binding_dependencies backs JSON dependency invalidation probes.
* ix_catalogue_org_name_trgm backs cold-path organization/company discovery.
* ix_cts_game_platforms backs game title-search platform predicates.
* ix_catalogue_game_browse_platforms backs the local game browse platform filter.
* ix_contributor_search_studio_name backs literal studio prefix search and browse.
* ix_cts_acronyms backs acronym quick-search branches.
* ix_contributor_search_person_game_works backs the game-only contributor browse.

They are retained because zero scans can reflect a cold path or a planner choice,
and dropping any would remove an active query contract. A future removal should
include a production EXPLAIN audit for the corresponding path.
"""

from alembic import op


revision = "mt167_pipeline_bloat_hygiene"
# The repository currently has two intentional migration branches. Joining
# both keeps this hygiene change the single application head.
down_revision = ("mt166_attr_repair", "z0a1b2c3d4e5")
branch_labels = None
depends_on = None


_TABLES = (
    "catalogue_credits",
    "catalogue_metadata_snapshots",
    "catalogue_contributor_search",
    "contributor_rank",
)


def upgrade() -> None:
    # These are table-local reloptions. They avoid per-write instrumentation and
    # let PostgreSQL reclaim churn-table dead tuples before they become bloat.
    for table in _TABLES:
        op.execute(
            f"ALTER TABLE {table} SET (autovacuum_vacuum_scale_factor = 0.03, "
            "autovacuum_analyze_scale_factor = 0.02)"
        )


def downgrade() -> None:
    for table in _TABLES:
        op.execute(
            f"ALTER TABLE {table} RESET (autovacuum_vacuum_scale_factor, "
            "autovacuum_analyze_scale_factor)"
        )

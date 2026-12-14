"""Add pg_trgm and slug search indexes on catalogue_entities for local search (3.4.2 / 3.4.5)."""

from alembic import op

revision = 'mt138_catalogue_search_trgm'
down_revision = 'mt137_fast_game_stats_trigger'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_game_name_trgm "
        "ON catalogue_entities USING gin (name gin_trgm_ops) "
        "WHERE kind = 'game'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_screen_name_trgm "
        "ON catalogue_entities USING gin (name gin_trgm_ops) "
        "WHERE kind IN ('movie', 'series')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_screen_orig_trgm "
        "ON catalogue_entities USING gin ("
        "COALESCE(attributes->>'original_title', attributes->>'original_name') gin_trgm_ops) "
        "WHERE kind IN ('movie', 'series')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_game_slug "
        "ON catalogue_entities ((attributes->>'igdb_slug')) "
        "WHERE kind = 'game' AND attributes ? 'igdb_slug'"
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_catalogue_game_slug")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_screen_orig_trgm")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_screen_name_trgm")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_game_name_trgm")

"""Add indexed exact-title and partial alias trigram indexes on catalogue_entities (3.4.2 / 3.4.5)."""

from alembic import op

revision = 'mt139_catalogue_alias_search_index'
down_revision = 'mt138_catalogue_search_trgm'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_game_lower_name "
        "ON catalogue_entities (lower(name)) "
        "WHERE kind = 'game'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_game_aliases_trgm "
        "ON catalogue_entities USING gin ("
        "((COALESCE(attributes->>'former_names', '') || ' ' || COALESCE(attributes->>'alternative_names', ''))) gin_trgm_ops) "
        "WHERE kind = 'game' AND (attributes ? 'former_names' OR attributes ? 'alternative_names')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_screen_lower_name "
        "ON catalogue_entities (lower(name)) "
        "WHERE kind IN ('movie', 'series')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_screen_lower_orig "
        "ON catalogue_entities (lower(COALESCE(attributes->>'original_title', attributes->>'original_name'))) "
        "WHERE kind IN ('movie', 'series') AND (attributes ? 'original_title' OR attributes ? 'original_name')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_catalogue_screen_aliases_trgm "
        "ON catalogue_entities USING gin ((attributes->>'aliases') gin_trgm_ops) "
        "WHERE kind IN ('movie', 'series') AND attributes ? 'aliases'"
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_catalogue_screen_aliases_trgm")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_screen_lower_orig")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_screen_lower_name")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_game_aliases_trgm")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_game_lower_name")

"""add partial indexes for fast local IGDB game browse, genres, platforms, and timeline"""

from alembic import op

revision = "mt153_game_browse_indexes"
down_revision = "mt152_contributor_browse_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_game_browse_popular
        ON catalogue_entities (
            (COALESCE((attributes->>'rating_count')::integer, 0)) DESC,
            (COALESCE((attributes->>'hypes')::integer, 0)) DESC,
            id ASC
        )
        WHERE kind = 'game' AND COALESCE((attributes->>'rating_count')::integer, 0) > 0
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_game_browse_hypes
        ON catalogue_entities (
            (COALESCE((attributes->>'hypes')::integer, 0)) DESC,
            (COALESCE((attributes->>'rating_count')::integer, 0)) DESC,
            id ASC
        )
        WHERE kind = 'game'
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_game_browse_release_date
        ON catalogue_entities (
            (attributes->>'release_date') DESC NULLS LAST,
            id ASC
        )
        WHERE kind = 'game' AND (attributes->>'release_date') IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_game_browse_genre_filters
        ON catalogue_entities USING gin (
            (jsonb_path_query_array(COALESCE(attributes->'genre_filters', '{}'::jsonb), '$.*'))
        )
        WHERE kind = 'game'
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_game_browse_platforms
        ON catalogue_entities USING gin ((attributes->'platforms') jsonb_path_ops)
        WHERE kind = 'game'
    """)


def downgrade() -> None:
    for name in (
        "ix_catalogue_game_browse_platforms",
        "ix_catalogue_game_browse_genre_filters",
        "ix_catalogue_game_browse_release_date",
        "ix_catalogue_game_browse_hypes",
        "ix_catalogue_game_browse_popular",
    ):
        op.execute(f"DROP INDEX IF EXISTS {name}")

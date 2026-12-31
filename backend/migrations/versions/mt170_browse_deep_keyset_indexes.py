"""Add composite partial indexes for deep keyset Movies/Series Browse sorts."""

from alembic import op

revision = "mt170_browse_deep_keyset_indexes"
down_revision = "mt169_allow_tenth_scores"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_screen_browse_popular
        ON catalogue_entities (
            kind,
            (COALESCE(NULLIF(attributes->>'popularity', '')::double precision, 0.0)) DESC,
            (COALESCE(NULLIF(attributes->>'vote_count', '')::integer, 0)) DESC,
            id ASC
        )
        WHERE kind IN ('movie', 'series')
          AND COALESCE(attributes->>'adult', 'false') <> 'true'
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_screen_browse_score
        ON catalogue_entities (
            kind,
            (COALESCE(NULLIF(attributes->>'vote_average', '')::double precision, 0.0)) DESC,
            (COALESCE(NULLIF(attributes->>'vote_count', '')::integer, 0)) DESC,
            id ASC
        )
        WHERE kind IN ('movie', 'series')
          AND COALESCE(attributes->>'adult', 'false') <> 'true'
    """)
    op.execute("ANALYZE catalogue_entities")


def downgrade() -> None:
    for name in (
        "ix_catalogue_screen_browse_score",
        "ix_catalogue_screen_browse_popular",
    ):
        op.execute(f"DROP INDEX IF EXISTS {name}")

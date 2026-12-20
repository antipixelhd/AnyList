"""add partial indexes for local screen Browse oldest/title sorts and refresh catalogue stats"""

from alembic import op

revision = "mt154_screen_browse_indexes"
down_revision = "mt153_game_browse_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_screen_browse_oldest
        ON catalogue_entities (
            kind,
            (COALESCE(attributes->>'release_date', attributes->>'first_air_date')) ASC NULLS LAST,
            id ASC
        )
        WHERE kind IN ('movie', 'series')
          AND COALESCE(attributes->>'release_date', attributes->>'first_air_date') IS NOT NULL
          AND COALESCE(attributes->>'release_date', attributes->>'first_air_date') <> ''
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_screen_browse_title
        ON catalogue_entities (kind, lower(name) ASC, id ASC)
        WHERE kind IN ('movie', 'series')
    """)
    op.execute("ANALYZE catalogue_entities")


def downgrade() -> None:
    for name in (
        "ix_catalogue_screen_browse_title",
        "ix_catalogue_screen_browse_oldest",
    ):
        op.execute(f"DROP INDEX IF EXISTS {name}")

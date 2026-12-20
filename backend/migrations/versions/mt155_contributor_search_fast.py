"""add partial trigram index on organization names for local game company discovery"""

from alembic import op

revision = "mt155_contributor_search_fast"
down_revision = "mt154_screen_browse_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_org_name_trgm
        ON catalogue_entities USING gin (name gin_trgm_ops)
        WHERE kind = 'organization'
    """)
    op.execute("ANALYZE catalogue_contributor_search")
    op.execute("ANALYZE catalogue_entities")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_catalogue_org_name_trgm")

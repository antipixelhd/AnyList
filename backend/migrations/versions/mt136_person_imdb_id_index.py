"""Index person IMDb IDs on catalogue_entities for fast credit bridging."""

from alembic import op

revision = 'mt136_person_imdb_id_index'
down_revision = 'mt135_game_list_facts'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_entities_person_imdb_id
        ON catalogue_entities ((attributes ->> 'imdb_id'))
        WHERE kind = 'person' AND (attributes ->> 'imdb_id') IS NOT NULL
    """)
    op.execute("ANALYZE catalogue_entities")


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_catalogue_entities_person_imdb_id")

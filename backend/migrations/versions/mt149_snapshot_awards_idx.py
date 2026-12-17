"""Add partial index for Awards Show snapshot checks in contributor timelines."""

from alembic import op

revision = "mt149_snapshot_awards_idx"
down_revision = "mt148_read_model_push_all"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_snapshot_awards_entity
            ON catalogue_metadata_snapshots (entity_id)
            WHERE provider IN ('tmdb', 'tvdb')
              AND kind IN ('movie', 'series')
              AND (
                  (payload -> 'genres') @> '[{"slug": "awards-show"}]'::jsonb
                  OR (payload -> 'genres') @> '["Awards Show"]'::jsonb
                  OR (payload -> 'genres') @> '[{"name": "Awards Show"}]'::jsonb
              )
    """)


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_catalogue_snapshot_awards_entity")

"""Reset saved minimum popularity preferences to 14."""
from alembic import op


revision = 'mt106_minimum_popularity'
down_revision = 'mt105_release_bundle_evidence'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE user_settings
        SET preferences = jsonb_set(preferences, '{minimum_popularity}', '14'::jsonb)
        WHERE jsonb_typeof(preferences) = 'object'
          AND preferences ? 'minimum_popularity'
          AND preferences->'minimum_popularity' IS DISTINCT FROM '14'::jsonb
    """)


def downgrade():
    # The previous account preferences cannot be reconstructed.
    pass

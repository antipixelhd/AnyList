"""Remove retired per-account screen discovery thresholds."""
import sqlalchemy as sa
from alembic import op


revision = 'mt107_fixed_discovery_floors'
down_revision = 'mt106_minimum_popularity'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE user_settings
        SET preferences = preferences - 'minimum_popularity' - 'discovery_tuning'
        WHERE jsonb_typeof(preferences) = 'object'
          AND preferences ?| ARRAY['minimum_popularity', 'discovery_tuning']
    """)
    op.drop_column('user_profiles', 'minimum_votes')


def downgrade():
    op.add_column('user_profiles', sa.Column('minimum_votes', sa.Integer(),
        nullable=False, server_default='250'))

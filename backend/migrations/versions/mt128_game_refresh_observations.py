"""Keep game refresh clocks alongside the catalogue display row."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = 'mt128_game_refresh_observations'
down_revision = 'mt127_series_release_sources'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('catalogue_entities', sa.Column('game_refresh_observations', JSONB))


def downgrade():
    op.drop_column('catalogue_entities', 'game_refresh_observations')

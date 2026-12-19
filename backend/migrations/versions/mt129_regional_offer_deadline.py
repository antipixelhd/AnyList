"""Store the existing price refresh deadline on the observed regional quote."""

import sqlalchemy as sa
from alembic import op

revision = 'mt129_regional_offer_deadline'
down_revision = 'mt128_game_refresh_observations'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('catalogue_steam_prices', sa.Column('refresh_after', sa.DateTime()))


def downgrade():
    op.drop_column('catalogue_steam_prices', 'refresh_after')

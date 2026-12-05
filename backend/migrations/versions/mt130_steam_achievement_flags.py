"""Store compact per-app unlock observations with existing Steam progress."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = 'mt130_steam_achievement_flags'
down_revision = 'mt129_regional_offer_deadline'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('steam_player_games', sa.Column('achievement_flags', JSONB(), nullable=True))


def downgrade():
    op.drop_column('steam_player_games', 'achievement_flags')

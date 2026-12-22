"""Order Steam Community groups and refresh old catalogues on next access."""
from alembic import op
import sqlalchemy as sa

revision = 'mt158_achievement_group_order'
down_revision = 'mt072_achievement_groups'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('game_achievements', sa.Column('group_order', sa.Integer(), nullable=True))
    # No provider burst on deployment. The existing job scheduler admits visited games.
    op.execute("""UPDATE catalogue_metadata_snapshots SET expires_at = NULL
                  WHERE provider = 'steam' AND kind = 'game_achievement_job'
                    AND lease_until IS NULL AND next_attempt_at IS NULL AND error_code IS NULL""")


def downgrade():
    op.drop_column('game_achievements', 'group_order')

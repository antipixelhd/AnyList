"""Track game release notification observations and ignores."""
from alembic import op
import sqlalchemy as sa

revision = 'mt161_game_release_notifications'
down_revision = 'mt160_show_list_counts_default'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('tracking_preferences', sa.Column('game_release_dates', sa.Boolean(), nullable=False, server_default='true'))
    op.add_column('tracking_preferences', sa.Column('game_releases', sa.Boolean(), nullable=False, server_default='true'))
    op.add_column('tracking_preferences', sa.Column('game_dlc_announcements', sa.Boolean(), nullable=False, server_default='true'))
    op.add_column('game_entries', sa.Column('listed_at', sa.DateTime(), nullable=True))
    op.create_table(
        'game_release_notification_observations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('work_id', sa.Integer(), sa.ForeignKey('catalogue_entities.id', ondelete='CASCADE'), nullable=False),
        sa.Column('baseline_date', sa.String(20)),
        sa.Column('observed_date', sa.String(20)),
        sa.Column('release_processed', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('updated_at', sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('user_id', 'work_id', name='uq_game_release_notification_observation'),
    )
    op.create_index('ix_game_release_notification_observations_user_id', 'game_release_notification_observations', ['user_id'])
    op.create_index('ix_game_release_notification_observations_work_id', 'game_release_notification_observations', ['work_id'])
    op.create_table(
        'game_release_notification_ignores',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('work_id', sa.Integer(), sa.ForeignKey('catalogue_entities.id', ondelete='CASCADE'), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('user_id', 'work_id', name='uq_game_release_notification_ignore'),
    )
    op.create_index('ix_game_release_notification_ignores_user_id', 'game_release_notification_ignores', ['user_id'])
    op.create_index('ix_game_release_notification_ignores_work_id', 'game_release_notification_ignores', ['work_id'])


def downgrade():
    op.drop_index('ix_game_release_notification_ignores_work_id', table_name='game_release_notification_ignores')
    op.drop_index('ix_game_release_notification_ignores_user_id', table_name='game_release_notification_ignores')
    op.drop_table('game_release_notification_ignores')
    op.drop_index('ix_game_release_notification_observations_work_id', table_name='game_release_notification_observations')
    op.drop_index('ix_game_release_notification_observations_user_id', table_name='game_release_notification_observations')
    op.drop_table('game_release_notification_observations')
    op.drop_column('game_entries', 'listed_at')
    op.drop_column('tracking_preferences', 'game_dlc_announcements')
    op.drop_column('tracking_preferences', 'game_releases')
    op.drop_column('tracking_preferences', 'game_release_dates')

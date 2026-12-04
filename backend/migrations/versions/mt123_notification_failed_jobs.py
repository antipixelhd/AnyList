"""Index the per-account check for potential sync failure notifications."""

import sqlalchemy as sa
from alembic import op

revision = 'mt123_notification_failed_jobs'
down_revision = 'mt122_profile_social_sources'
branch_labels = depends_on = None


def upgrade():
    op.create_index('ix_sync_jobs_failed_user', 'sync_jobs', ['user_id'],
                    postgresql_where=sa.text("status = 'failed'"))


def downgrade():
    op.drop_index('ix_sync_jobs_failed_user', table_name='sync_jobs')

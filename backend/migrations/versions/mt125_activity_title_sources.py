"""Index title milestone source references alongside shared activity cards."""

from alembic import op


revision = 'mt125_activity_title_sources'
down_revision = 'mt124_activity_cards'
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE activity_title_sources (
            author_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind text NOT NULL CHECK (kind IN ('movie', 'series')),
            subject_id integer NOT NULL,
            source_group text NOT NULL,
            milestone text NOT NULL CHECK (milestone IN ('completed', 'season', 'status')),
            event_id integer NOT NULL,
            sort_at timestamp without time zone NOT NULL,
            PRIMARY KEY (author_id, subject_id, source_group, milestone)
        )
    """)
    op.execute("""CREATE INDEX ix_activity_title_sources_rank ON activity_title_sources
        (kind, subject_id, author_id, milestone, sort_at DESC, event_id DESC)""")
    op.execute('CREATE INDEX ix_activity_card_jobs_author ON activity_card_jobs (author_id, domain, subject_id)')
    op.execute("DELETE FROM activity_card_backfill WHERE domain = 'screen'")


def downgrade():
    op.execute('DROP INDEX ix_activity_card_jobs_author')
    op.execute('DROP TABLE activity_title_sources')

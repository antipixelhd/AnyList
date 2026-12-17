"""Add partial provider/kind due index and statement-level wake triggers for background queues."""

from alembic import op

revision = "mt146_worker_queue_signals"
down_revision = "mt145_contributor_tabs"
branch_labels = None
depends_on = None

_QUEUE_TRIGGERS = (
    ("activity_card_jobs", "INSERT OR UPDATE", "activity_cards"),
    ("season_reconcile_jobs", "INSERT OR UPDATE", "season_completion"),
    ("contributor_rank_dirty", "INSERT OR UPDATE", "contributor_ranks"),
    (
        "game_stats_state",
        "INSERT OR UPDATE OF next_due_at, source_revision, metadata_source_revision",
        "game_statistics",
    ),
)


def upgrade():
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_catalogue_snapshot_provider_kind_due
        ON catalogue_metadata_snapshots (provider, kind, next_attempt_at, id)
        WHERE next_attempt_at IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION notify_anylist_work_wake() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('anylist_work_wake', TG_ARGV[0]);
            RETURN NULL;
        END;
        $$
        """
    )
    for table, events, topic in _QUEUE_TRIGGERS:
        trigger = f"trg_notify_work_wake_{topic}"
        op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {table}")
        op.execute(
            f"""
            CREATE TRIGGER {trigger}
            AFTER {events} ON {table}
            FOR EACH STATEMENT
            EXECUTE FUNCTION notify_anylist_work_wake('{topic}')
            """
        )


def downgrade():
    for table, _events, topic in _QUEUE_TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS trg_notify_work_wake_{topic} ON {table}")
    op.execute("DROP FUNCTION IF EXISTS notify_anylist_work_wake()")
    op.execute("DROP INDEX IF EXISTS ix_catalogue_snapshot_provider_kind_due")

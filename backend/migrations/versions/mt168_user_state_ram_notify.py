"""Notify read-sidecar viewer caches when per-user tracking or settings state changes."""

from alembic import op


revision = "mt168_user_state_ram_notify"
down_revision = "mt167_device_grant_ram_notify"
branch_labels = None
depends_on = None

USER_STATE_TABLES = (
    "tracked_entries",
    "game_entries",
    "game_child_states",
    "media_favorites",
    "game_favorites",
    "user_settings",
    "collections",
    "streaming_library_intents",
    "tracking_preferences",
)


def _is_postgresql() -> bool:
    bind = op.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgresql():
        return
    op.execute(
        """
        CREATE OR REPLACE FUNCTION user_state_ram_notify_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            target_user_id bigint;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                target_user_id := OLD.user_id;
            ELSE
                target_user_id := NEW.user_id;
            END IF;
            IF target_user_id IS NOT NULL THEN
                PERFORM pg_notify('anylist_rm_inval', 'user|' || target_user_id::text);
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.user_id IS DISTINCT FROM NEW.user_id AND OLD.user_id IS NOT NULL THEN
                PERFORM pg_notify('anylist_rm_inval', 'user|' || OLD.user_id::text);
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    for table in USER_STATE_TABLES:
        trg = f"trg_{table}_user_state_notify"
        op.execute(f"DROP TRIGGER IF EXISTS {trg} ON {table}")
        op.execute(
            f"""
            CREATE TRIGGER {trg}
            AFTER INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION user_state_ram_notify_changed()
            """
        )


def downgrade() -> None:
    if not _is_postgresql():
        return
    for table in USER_STATE_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_user_state_notify ON {table}")
    op.execute("DROP FUNCTION IF EXISTS user_state_ram_notify_changed()")

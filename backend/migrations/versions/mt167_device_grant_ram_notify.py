"""Notify read-model caches when an OAuth device grant is revoked or used."""

from alembic import op


revision = "mt167_device_grant_ram_notify"
down_revision = "mt166_auth_user_ram_notify"
branch_labels = None
depends_on = None


def _is_postgresql() -> bool:
    bind = op.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgresql():
        return
    op.execute(
        """
        CREATE OR REPLACE FUNCTION oauth_device_grant_notify_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE'
               OR OLD.status IS DISTINCT FROM NEW.status
               OR OLD.revoked_at IS DISTINCT FROM NEW.revoked_at THEN
                PERFORM pg_notify('anylist_rm_inval', 'grant|' || OLD.id::text);
                IF OLD.user_id IS NOT NULL THEN
                    PERFORM pg_notify('anylist_rm_inval', 'auth|' || OLD.user_id::text);
                END IF;
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_oauth_device_grant_notify ON oauth_device_grants")
    op.execute(
        """
        CREATE TRIGGER trg_oauth_device_grant_notify
        AFTER UPDATE OR DELETE ON oauth_device_grants
        FOR EACH ROW EXECUTE FUNCTION oauth_device_grant_notify_changed()
        """
    )


def downgrade() -> None:
    if not _is_postgresql():
        return
    op.execute("DROP TRIGGER IF EXISTS trg_oauth_device_grant_notify ON oauth_device_grants")
    op.execute("DROP FUNCTION IF EXISTS oauth_device_grant_notify_changed()")

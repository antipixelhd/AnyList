"""Notify authenticated-user RAM snapshots when account state changes."""

from alembic import op


revision = "mt166_auth_user_ram_notify"
down_revision = ("mt165_search_ram_completion", "mt167_pipeline_bloat_hygiene")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION auth_user_notify_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('anylist_rm_inval', 'auth|' || COALESCE(NEW.id, OLD.id)::text);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION auth_user_profile_notify_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('anylist_rm_inval', 'auth|' || COALESCE(NEW.user_id, OLD.user_id)::text);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_auth_user_notify_upd ON users")
    op.execute("""
        CREATE TRIGGER trg_auth_user_notify_upd
        AFTER UPDATE ON users
        FOR EACH ROW EXECUTE FUNCTION auth_user_notify_changed()
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_auth_user_notify_del ON users")
    op.execute("""
        CREATE TRIGGER trg_auth_user_notify_del
        AFTER DELETE ON users
        FOR EACH ROW EXECUTE FUNCTION auth_user_notify_changed()
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_auth_user_profile_notify ON user_profiles")
    op.execute("""
        CREATE TRIGGER trg_auth_user_profile_notify
        AFTER INSERT OR UPDATE OR DELETE ON user_profiles
        FOR EACH ROW EXECUTE FUNCTION auth_user_profile_notify_changed()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_auth_user_profile_notify ON user_profiles")
    op.execute("DROP FUNCTION IF EXISTS auth_user_profile_notify_changed()")
    op.execute("DROP TRIGGER IF EXISTS trg_auth_user_notify_del ON users")
    op.execute("DROP TRIGGER IF EXISTS trg_auth_user_notify_upd ON users")
    op.execute("DROP FUNCTION IF EXISTS auth_user_notify_changed()")

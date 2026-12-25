"""Push-notify RAM-resident read model caches when read_model_documents change."""

from alembic import op

revision = "mt164_rm_ram_notify"
down_revision = "mt163_fix_rm_capture_source"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION read_model_notify_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            row_count integer;
            payload text;
        BEGIN
            SELECT count(*) INTO row_count FROM changed;
            IF row_count = 0 THEN
                RETURN NULL;
            END IF;
            IF row_count > 32 THEN
                PERFORM pg_notify('anylist_rm_inval', '*');
                RETURN NULL;
            END IF;
            SELECT string_agg(
                DISTINCT namespace || '|' || identity || '|' || variant || '|' || schema_version::text,
                E'\n'
            ) INTO payload
            FROM changed;
            IF payload IS NULL OR payload = '' THEN
                RETURN NULL;
            END IF;
            IF octet_length(payload) > 7500 THEN
                PERFORM pg_notify('anylist_rm_inval', '*');
            ELSE
                PERFORM pg_notify('anylist_rm_inval', payload);
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_rm_doc_notify_upd ON read_model_documents")
    op.execute("""
        CREATE TRIGGER trg_rm_doc_notify_upd
        AFTER UPDATE ON read_model_documents
        REFERENCING NEW TABLE AS changed
        FOR EACH STATEMENT
        EXECUTE FUNCTION read_model_notify_changed()
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_rm_doc_notify_del ON read_model_documents")
    op.execute("""
        CREATE TRIGGER trg_rm_doc_notify_del
        AFTER DELETE ON read_model_documents
        REFERENCING OLD TABLE AS changed
        FOR EACH STATEMENT
        EXECUTE FUNCTION read_model_notify_changed()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_rm_doc_notify_del ON read_model_documents")
    op.execute("DROP TRIGGER IF EXISTS trg_rm_doc_notify_upd ON read_model_documents")
    op.execute("DROP FUNCTION IF EXISTS read_model_notify_changed()")

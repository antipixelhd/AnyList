"""Fix read_model_capture_source() trigger function on tables without a kind column."""

from alembic import op

revision = "mt163_fix_read_model_capture_source"
down_revision = "mt162_beta_performance_pass"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION read_model_capture_source() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            old_key bigint;
            new_key bigint;
        BEGIN
            IF TG_OP = 'INSERT' AND TG_ARGV[0] IN ('entity', 'media') THEN
                RETURN NULL;
            END IF;
            IF TG_OP <> 'INSERT' THEN
                IF TG_ARGV[1] = 'media_id' THEN
                    old_key := OLD.media_id;
                ELSE
                    old_key := OLD.id;
                END IF;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                IF TG_ARGV[1] = 'media_id' THEN
                    new_key := NEW.media_id;
                ELSE
                    new_key := NEW.id;
                END IF;
            END IF;
            IF old_key IS NOT NULL AND old_key IS DISTINCT FROM new_key THEN
                PERFORM read_model_bump_source(TG_ARGV[0], old_key, TG_ARGV[2]::boolean);
            END IF;
            IF new_key IS NOT NULL THEN
                PERFORM read_model_bump_source(TG_ARGV[0], new_key, false);
            END IF;
            RETURN NULL;
        END;
        $$
    """)


def downgrade() -> None:
    # Keeping the fixed trigger body on downgrade is safe and avoids
    # re-introducing UndefinedColumnError on tables without a kind column.
    pass

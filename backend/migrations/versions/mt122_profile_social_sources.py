"""Invalidate both endpoints of changed follow edges in the authoritative transaction."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes


revision = 'mt122_profile_social_sources'
down_revision = 'mt121_profile_activity_sources'
branch_labels = depends_on = None


def upgrade():
    for action, transition in _EVENTS.items():
        name = f'profile_social_follows_{action.lower()}'
        changes = _changes('follower_id, following_id', '', action)
        op.execute(f"""
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM read_model_bump_source('profile_social', owners.id, false)
                FROM (
                    WITH changes AS ({changes}), endpoints AS (
                        SELECT follower_id AS id FROM changes
                        UNION
                        SELECT following_id FROM changes
                    )
                    SELECT users.id FROM endpoints JOIN users USING (id) ORDER BY users.id
                ) owners;
                RETURN NULL;
            END;
            $$;
        """)
        op.execute(f"""
            CREATE TRIGGER {name} AFTER {action} ON follows REFERENCING {transition}
            FOR EACH STATEMENT EXECUTE FUNCTION {name}();
        """)
    op.execute("""
        CREATE FUNCTION detach_profile_social() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            -- Merge both FK cascade batches before taking any survivor revision locks.
            PERFORM id FROM follows WHERE follower_id = OLD.id OR following_id = OLD.id ORDER BY id FOR UPDATE;
            DELETE FROM follows WHERE follower_id = OLD.id OR following_id = OLD.id;
            RETURN OLD;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER detach_profile_social BEFORE DELETE ON users
        FOR EACH ROW EXECUTE FUNCTION detach_profile_social();
    """)
    op.execute("""
        CREATE FUNCTION remove_profile_social() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('profile_social', OLD.id, true);
            DELETE FROM read_model_documents WHERE namespace = 'profile_social' AND identity = OLD.id::text;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER remove_profile_social AFTER DELETE ON users
        FOR EACH ROW EXECUTE FUNCTION remove_profile_social();
    """)


def downgrade():
    op.execute('DROP TRIGGER remove_profile_social ON users')
    op.execute('DROP FUNCTION remove_profile_social()')
    op.execute('DROP TRIGGER detach_profile_social ON users')
    op.execute('DROP FUNCTION detach_profile_social()')
    for action in _EVENTS:
        name = f'profile_social_follows_{action.lower()}'
        op.execute(f'DROP TRIGGER {name} ON follows')
        op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'profile_social'")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope = 'profile_social'")

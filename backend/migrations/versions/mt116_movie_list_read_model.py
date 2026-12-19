"""Capture movie membership changes once per affected owner and statement."""

from alembic import op


revision = 'mt116_movie_list_read_model'
down_revision = 'mt115_related_vote_sources'
branch_labels = depends_on = None

SCOPE = 'profile_movie_membership'
INPUTS = {
    'tracked_entries': ('id, user_id, media_id, status, rating_mode, manual_score, '
                        'season_scores, progress, favorite, updated_at', ''),
    'media_favorites': ('user_id, media_id', ''),
    'watch_events': ('id, user_id, media_id', 'WHERE completed'),
}
OPERATIONS = {'INSERT': 'NEW TABLE AS new_rows', 'UPDATE': 'OLD TABLE AS old_rows NEW TABLE AS new_rows',
              'DELETE': 'OLD TABLE AS old_rows'}


def upgrade():
    for table, (fields, condition) in INPUTS.items():
        new = f'SELECT {fields} FROM new_rows {condition}'
        old = f'SELECT {fields} FROM old_rows {condition}'
        changes = {'INSERT': new, 'DELETE': old, 'UPDATE': f'({new} EXCEPT {old}) UNION ALL ({old} EXCEPT {new})'}
        tracked = ('' if table == 'tracked_entries' else
                   'JOIN tracked_entries USING (user_id, media_id)')
        for operation, tables in OPERATIONS.items():
            name = f'capture_movie_list_{table}_{operation.lower()}'
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM read_model_bump_source('{SCOPE}', affected.user_id, false)
                    FROM (
                        SELECT DISTINCT changes.user_id FROM ({changes[operation]}) AS changes
                        {tracked}
                        JOIN media ON media.id = changes.media_id AND media.media_type = 'movie'
                        ORDER BY changes.user_id
                    ) AS affected;
                    RETURN NULL;
                END;
                $$;
            """)
            op.execute(f"""
                CREATE TRIGGER {name}
                AFTER {operation} ON {table} REFERENCING {tables} FOR EACH STATEMENT
                EXECUTE FUNCTION {name}();
            """)

    op.execute(f"""
        CREATE FUNCTION capture_movie_list_type() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            owner_id integer;
        BEGIN
            FOR owner_id IN
                SELECT DISTINCT user_id FROM tracked_entries WHERE media_id = OLD.id ORDER BY user_id
            LOOP
                PERFORM read_model_bump_source('{SCOPE}', owner_id, false);
            END LOOP;
            RETURN OLD;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER capture_movie_list_type AFTER UPDATE OF media_type ON media FOR EACH ROW
        WHEN (OLD.media_type IS DISTINCT FROM NEW.media_type AND 'movie' IN (OLD.media_type, NEW.media_type))
        EXECUTE FUNCTION capture_movie_list_type();
    """)
    op.execute("""
        CREATE TRIGGER capture_movie_list_remove BEFORE DELETE ON media FOR EACH ROW
        WHEN (OLD.media_type = 'movie') EXECUTE FUNCTION capture_movie_list_type();
    """)
    op.execute(f"""
        CREATE FUNCTION remove_movie_list_owner() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('{SCOPE}', OLD.id, true);
            DELETE FROM read_model_documents WHERE namespace = '{SCOPE}' AND identity = OLD.id::text;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER remove_movie_list_owner AFTER DELETE ON users FOR EACH ROW
        EXECUTE FUNCTION remove_movie_list_owner();
    """)


def downgrade():
    op.execute('DROP TRIGGER remove_movie_list_owner ON users')
    op.execute('DROP FUNCTION remove_movie_list_owner()')
    op.execute('DROP TRIGGER capture_movie_list_type ON media')
    op.execute('DROP TRIGGER capture_movie_list_remove ON media')
    op.execute('DROP FUNCTION capture_movie_list_type()')
    for table in INPUTS:
        for operation in OPERATIONS:
            name = f'capture_movie_list_{table}_{operation.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute(f"DELETE FROM read_model_documents WHERE namespace = '{SCOPE}'")
    op.execute(f"DELETE FROM read_model_source_revisions WHERE scope = '{SCOPE}'")

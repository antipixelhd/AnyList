"""Track prepared Series, combined screen and Games list inputs."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes
from migrations.versions.mt116_movie_list_read_model import INPUTS as _MOVIE_INPUTS, OPERATIONS as _MOVIE_EVENTS


revision = 'mt117_profile_list_inputs'
down_revision = 'mt116_movie_list_read_model'
branch_labels = depends_on = None

SERIES = 'profile_series_membership'
GAME = 'profile_game_membership'
NAMESPACES = "'profile_screen_inputs', 'profile_game_membership'"
SCOPES = f"'{SERIES}', '{GAME}'"
SERIES_MEDIA = "JOIN media ON media.id = changes.media_id AND media.media_type = 'series'"
INPUTS = {
    'tracked_entries': (SERIES, 'id, user_id, media_id, status, rating_mode, manual_score, season_scores, progress, '
                        'updated_at, season_cursor, season_list_statuses, favorite', '', SERIES_MEDIA),
    'media_favorites': (SERIES, 'user_id, media_id', '', SERIES_MEDIA),
    'game_entries': (GAME, 'id, user_id, work_id, status, score, total_seconds, updated_at', '', ''),
    'game_child_states': (GAME, 'id, user_id, work_id, status, score, updated_at, base_work_id, base_entry_id',
                          'WHERE base_entry_id IS NOT NULL', ''),
    'game_favorites': (GAME, 'user_id, work_id', '', ''),
}


def upgrade():
    _movie_observers(restrict_tracked=False)
    # Existing documents may predate the independent-write fence or byte cap.
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'profile_movie_membership'")
    for table, (scope, columns, where, join) in INPUTS.items():
        for action, transition in _EVENTS.items():
            name = f'capture_profile_list_{table}_{action.lower()}'
            changes = _changes(columns, where, action)
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM read_model_bump_source('{scope}', owners.user_id, false)
                    FROM (
                        SELECT DISTINCT changes.user_id FROM ({changes}) AS changes {join}
                        ORDER BY changes.user_id
                    ) AS owners;
                    RETURN NULL;
                END;
                $$;
            """)
            op.execute(f"""
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {transition}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}();
            """)

    op.execute(f"""
        CREATE FUNCTION capture_series_list_type() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('{SERIES}', owners.user_id, false)
            FROM (SELECT user_id FROM tracked_entries WHERE media_id = OLD.id ORDER BY user_id) AS owners;
            RETURN OLD;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER capture_series_list_type AFTER UPDATE OF media_type ON media FOR EACH ROW
        WHEN (OLD.media_type IS DISTINCT FROM NEW.media_type AND 'series' IN (OLD.media_type, NEW.media_type))
        EXECUTE FUNCTION capture_series_list_type();
    """)
    op.execute("""
        CREATE TRIGGER capture_series_list_remove BEFORE DELETE ON media FOR EACH ROW
        WHEN (OLD.media_type = 'series') EXECUTE FUNCTION capture_series_list_type();
    """)
    op.execute(f"""
        CREATE FUNCTION remove_profile_list_owner() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('{GAME}', OLD.id, true);
            PERFORM read_model_bump_source('{SERIES}', OLD.id, true);
            DELETE FROM read_model_documents WHERE namespace IN ({NAMESPACES}) AND identity = OLD.id::text;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER remove_profile_list_owner AFTER DELETE ON users FOR EACH ROW
        EXECUTE FUNCTION remove_profile_list_owner();
    """)


def _movie_observers(*, restrict_tracked):
    # Independent favorites and completed watch events can commit concurrently
    # with the first tracked row. Both writes must fence an in-flight builder.
    tracked = 'JOIN tracked_entries USING (user_id, media_id)' if restrict_tracked else ''
    for table in ('media_favorites', 'watch_events'):
        columns, where = _MOVIE_INPUTS[table]
        before = f'SELECT {columns} FROM old_rows {where}'
        after = f'SELECT {columns} FROM new_rows {where}'
        changes = {'INSERT': after, 'DELETE': before, 'UPDATE': f'({after} EXCEPT {before}) UNION ALL ({before} EXCEPT {after})'}
        for action in _MOVIE_EVENTS:
            name = f'capture_movie_list_{table}_{action.lower()}'
            op.execute(f"""
                CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM read_model_bump_source('profile_movie_membership', owners.user_id, false)
                    FROM (
                        SELECT DISTINCT changes.user_id FROM ({changes[action]}) AS changes {tracked}
                        JOIN media ON media.id = changes.media_id AND media.media_type = 'movie'
                        ORDER BY changes.user_id
                    ) AS owners;
                    RETURN NULL;
                END;
                $$;
            """)


def downgrade():
    _movie_observers(restrict_tracked=True)
    op.execute('DROP TRIGGER remove_profile_list_owner ON users')
    op.execute('DROP FUNCTION remove_profile_list_owner()')
    op.execute('DROP TRIGGER capture_series_list_type ON media')
    op.execute('DROP TRIGGER capture_series_list_remove ON media')
    op.execute('DROP FUNCTION capture_series_list_type()')
    for table in INPUTS:
        for action in _EVENTS:
            name = f'capture_profile_list_{table}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute(f'DELETE FROM read_model_documents WHERE namespace IN ({NAMESPACES})')
    op.execute(f'DELETE FROM read_model_source_revisions WHERE scope IN ({SCOPES})')

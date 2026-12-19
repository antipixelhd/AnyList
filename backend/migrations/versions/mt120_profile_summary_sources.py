"""Fence the compact profile Overview summary independently of Favorites."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes


revision = 'mt120_profile_summary_sources'
down_revision = 'mt119_profile_favorite_sources'
branch_labels = None
depends_on = None

_INPUTS = {
    'tracked_entries': (
        'user_id, media_id, status, rating_mode, manual_score, season_scores::jsonb', '',
        "SELECT 'profile_summary' AS scope, user_id AS id FROM changes",
    ),
    'watch_events': (
        'id, user_id, media_id, play_count', 'WHERE completed AND watched_at IS NOT NULL',
        "SELECT 'profile_summary' AS scope, user_id AS id FROM changes",
    ),
    'shows': (
        'id, tmdb_id, tvdb_id', '',
        """SELECT 'profile_summary_tmdb_show' AS scope, tmdb_id AS id FROM changes WHERE tmdb_id IS NOT NULL
           UNION SELECT 'profile_summary_tvdb_show', tvdb_id FROM changes WHERE tvdb_id IS NOT NULL""",
    ),
}


def upgrade():
    for table, (columns, where, sources) in _INPUTS.items():
        for action, transition in _EVENTS.items():
            name = f'profile_summary_{table}_{action.lower()}'
            changes = _changes(columns, where, action)
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM read_model_bump_source(source.scope, source.id, false)
                    FROM (WITH changes AS ({changes})
                          SELECT DISTINCT scope, id FROM ({sources}) AS inputs
                          ORDER BY scope, id) AS source;
                    RETURN NULL;
                END;
                $$;
            """)
            op.execute(f"""
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {transition}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}();
            """)
    op.execute("""
        CREATE FUNCTION remove_profile_summary() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('profile_summary', OLD.id, true);
            DELETE FROM read_model_documents WHERE namespace = 'profile_overview' AND identity = OLD.id::text;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER remove_profile_summary AFTER DELETE ON users
        FOR EACH ROW EXECUTE FUNCTION remove_profile_summary();
    """)


def downgrade():
    op.execute('DROP TRIGGER remove_profile_summary ON users')
    op.execute('DROP FUNCTION remove_profile_summary()')
    for table in _INPUTS:
        for action in _EVENTS:
            name = f'profile_summary_{table}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'profile_overview'")
    op.execute("""DELETE FROM read_model_source_revisions
        WHERE scope IN ('profile_summary', 'profile_summary_tmdb_show', 'profile_summary_tvdb_show')""")

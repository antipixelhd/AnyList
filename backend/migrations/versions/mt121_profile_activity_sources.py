"""Fence the profile Overview's independent activity sections."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes


revision = 'mt121_profile_activity_sources'
down_revision = 'mt120_profile_summary_sources'
branch_labels = None
depends_on = None

_INPUTS = {
    'tracking_activity': ('screen', 'id, user_id, media_id, status, score, payload::jsonb, created_at', ''),
    'tracked_entries': ('screen', 'user_id, media_id, rating_mode, manual_score, season_scores::jsonb', ''),
    'ratings': ('screen', 'id, user_id, media_id, season_number, episode_order, rating', ''),
    'game_activity': ('game', 'id, user_id, work_id, status, score, payload, created_at', ''),
    'game_entries': ('game', 'user_id, work_id, completion_seconds', ''),
    'game_child_states': ('game', 'user_id, work_id', 'WHERE base_entry_id IS NOT NULL'),
}


def upgrade():
    for table, (variant, columns, where) in _INPUTS.items():
        for action, transition in _EVENTS.items():
            name = f'profile_activity_{table}_{action.lower()}'
            changes = _changes(columns, where, action)
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM read_model_bump_source('profile_activity_{variant}', owners.user_id, false)
                    FROM (SELECT DISTINCT user_id FROM ({changes}) changes ORDER BY user_id) owners;
                    RETURN NULL;
                END;
                $$;
            """)
            op.execute(f"""
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {transition}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}();
            """)
    op.execute("""
        CREATE FUNCTION remove_profile_activity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('profile_activity_game', OLD.id, true);
            PERFORM read_model_bump_source('profile_activity_screen', OLD.id, true);
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER remove_profile_activity AFTER DELETE ON users
        FOR EACH ROW EXECUTE FUNCTION remove_profile_activity();
    """)


def downgrade():
    op.execute('DROP TRIGGER remove_profile_activity ON users')
    op.execute('DROP FUNCTION remove_profile_activity()')
    for table in _INPUTS:
        for action in _EVENTS:
            name = f'profile_activity_{table}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute("""DELETE FROM read_model_documents
        WHERE namespace = 'profile_overview' AND variant IN ('screen_activity', 'game_activity')""")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope IN ('profile_activity_game', 'profile_activity_screen')")

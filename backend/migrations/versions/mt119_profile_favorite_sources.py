"""Fence independently prepared screen and game Favorites."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes


revision = 'mt119_profile_favorite_sources'
down_revision = 'mt118_profile_placement_sources'
branch_labels = None
depends_on = None

_INPUTS = {
    'tracked_entries': ('screen', 'user_id, media_id', 'WHERE favorite IS TRUE'),
    'media_favorites': ('screen', 'user_id, media_id', ''),
    'tracking_preferences': ('screen', 'user_id, favorite_order::jsonb', 'WHERE favorite_order IS NOT NULL'),
    'game_favorites': ('game', 'user_id, work_id, position', ''),
}


def upgrade():
    for table, (variant, columns, where) in _INPUTS.items():
        for action, transition in _EVENTS.items():
            name = f'profile_favorite_{table}_{action.lower()}'
            changes = _changes(columns, where, action)
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM read_model_bump_source('profile_favorite_{variant}', owners.user_id, false)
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
        CREATE FUNCTION remove_profile_favorites() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('profile_favorite_game', OLD.id, true);
            PERFORM read_model_bump_source('profile_favorite_screen', OLD.id, true);
            DELETE FROM read_model_documents WHERE namespace = 'profile_favorites' AND identity = OLD.id::text;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER remove_profile_favorites AFTER DELETE ON users
        FOR EACH ROW EXECUTE FUNCTION remove_profile_favorites();
    """)


def downgrade():
    op.execute('DROP TRIGGER remove_profile_favorites ON users')
    op.execute('DROP FUNCTION remove_profile_favorites()')
    for table in _INPUTS:
        for action in _EVENTS:
            name = f'profile_favorite_{table}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'profile_favorites'")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope IN ('profile_favorite_game', 'profile_favorite_screen')")

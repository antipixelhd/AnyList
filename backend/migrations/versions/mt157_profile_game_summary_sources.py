"""Invalidate the compact profile summary when tracked games change."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes


revision = 'mt157_profile_game_summary_sources'
down_revision = 'mt156_screen_search_fast'
branch_labels = None
depends_on = None


def upgrade():
    for action, transition in _EVENTS.items():
        name = f'profile_summary_game_entries_{action.lower()}'
        changes = _changes(
            'user_id, status, score, total_seconds',
            '', action,
        )
        op.execute(f"""
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM read_model_bump_source('profile_summary', user_id, false)
                FROM (SELECT DISTINCT user_id FROM ({changes}) changes ORDER BY user_id) owners;
                RETURN NULL;
            END;
            $$;
        """)
        op.execute(f"""
            CREATE TRIGGER {name} AFTER {action} ON game_entries REFERENCING {transition}
            FOR EACH STATEMENT EXECUTE FUNCTION {name}();
        """)


def downgrade():
    for action in _EVENTS:
        name = f'profile_summary_game_entries_{action.lower()}'
        op.execute(f'DROP TRIGGER {name} ON game_entries')
        op.execute(f'DROP FUNCTION {name}()')

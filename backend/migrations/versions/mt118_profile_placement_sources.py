"""Track exact source revisions for indexed profile placements."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes


revision = 'mt118_profile_placement_sources'
down_revision = 'mt117_profile_list_inputs'
branch_labels = None
depends_on = None

# These sources match membership inputs. Display-only metadata and editor
# overlays remain in the canonical card reader.
_SOURCES = {
    'tracked_entries': (
        'user_id, media_id, status, rating_mode, manual_score, season_scores, progress, '
        'updated_at, season_cursor, season_list_statuses, favorite',
        '', "SELECT 'screen_placement_entry' AS scope, screen_placement_pair(user_id, media_id) AS id FROM changes"),
    'media_favorites': (
        'user_id, media_id', '',
        "SELECT 'screen_placement_entry' AS scope, screen_placement_pair(user_id, media_id) AS id FROM changes"),
    'ratings': (
        'user_id, media_id, season_number, episode_order, rating', 'WHERE season_number > 0',
        "SELECT 'screen_placement_entry' AS scope, screen_placement_pair(user_id, media_id) AS id FROM changes"),
    'season_tracking': (
        'user_id, season_id, watched_episodes, completed', 'WHERE current',
        """SELECT 'screen_placement_entry' AS scope, screen_placement_pair(c.user_id, s.media_id) AS id
           FROM changes c JOIN series_seasons s ON s.id = c.season_id"""),
    'series_seasons': (
        'id, media_id, season_number, episode_order, episode_ids, metadata_payload', '',
        "SELECT 'screen_placement_seasons' AS scope, media_id::bigint AS id FROM changes"),
    'media': (
        'id, tmdb_id, tvdb_id, season_number, release_date, tmdb_data -> \'tracking_import_released\'',
        "WHERE media_type = 'episode'",
        """SELECT 'screen_placement_tmdb_episode' AS scope, tmdb_id::bigint AS id FROM changes WHERE tmdb_id IS NOT NULL
           UNION SELECT 'screen_placement_tvdb_episode', tvdb_id::bigint FROM changes WHERE tvdb_id IS NOT NULL
           UNION SELECT 'screen_placement_local_episode', id::bigint FROM changes"""),
}


def upgrade():
    op.execute("""
        CREATE FUNCTION screen_placement_pair(integer, integer) RETURNS bigint
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT ($1::bigint << 32) | ($2::bigint & 4294967295);
        $$
    """)
    op.execute("""
        CREATE TABLE screen_profile_placement_activation (
            enabled boolean PRIMARY KEY CHECK (enabled)
        )
    """)
    op.execute("""
        CREATE TABLE screen_profile_placements (
            user_id integer REFERENCES users(id) ON DELETE CASCADE,
            media_id integer REFERENCES media(id) ON DELETE CASCADE,
            base_title varchar(500) NOT NULL,
            anime boolean NOT NULL,
            valid_until timestamptz,
            dependencies jsonb NOT NULL,
            episode_ids integer[] NOT NULL,
            watched_ids integer[] NOT NULL,
            placement jsonb,
            PRIMARY KEY (user_id, media_id)
        )
    """)
    op.execute("""
        CREATE TABLE screen_profile_placement_rows (
            user_id integer NOT NULL,
            media_id integer NOT NULL,
            row_id bigint NOT NULL,
            ordinal integer NOT NULL,
            title text NOT NULL,
            status varchar(16) NOT NULL,
            score double precision,
            progress integer NOT NULL,
            updated_at timestamp,
            year text,
            genres text[] NOT NULL,
            favorite boolean NOT NULL,
            PRIMARY KEY (user_id, media_id, row_id),
            FOREIGN KEY (user_id, media_id) REFERENCES screen_profile_placements ON DELETE CASCADE
        )
    """)
    for table, (columns, where, sources) in _SOURCES.items():
        for action, transition in _EVENTS.items():
            name = f'capture_placement_{table}_{action.lower()}'
            changed = _changes(columns, where, action)
            cleanup = ''
            if table == 'tracked_entries' and action != 'INSERT':
                cleanup = """
                    DELETE FROM screen_profile_placements p USING before_rows b
                    WHERE p.user_id = b.user_id AND p.media_id = b.media_id AND NOT EXISTS (
                        SELECT FROM tracked_entries t WHERE t.user_id = b.user_id AND t.media_id = b.media_id
                    );
                """
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO read_model_source_revisions (scope, source_id, revision)
                    WITH changes AS ({changed})
                    SELECT DISTINCT scope, id, 1 FROM ({sources}) keys ORDER BY scope, id
                    ON CONFLICT (scope, source_id) DO UPDATE SET
                        revision = read_model_source_revisions.revision + 1;
                    {cleanup}
                    RETURN NULL;
                END;
                $$
            """)
            op.execute(f"""
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {transition}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}()
            """)
            # The storage can roll out before capture and delivery qualify.
            op.execute(f'ALTER TABLE {table} DISABLE TRIGGER {name}')


def activate_capture():
    """Enable capture transactionally on a new, empty projection."""
    for table in sorted(_SOURCES):
        for action in _EVENTS:
            op.execute(f'ALTER TABLE {table} ENABLE TRIGGER capture_placement_{table}_{action.lower()}')
    op.execute('INSERT INTO screen_profile_placement_activation (enabled) VALUES (true)')



def downgrade():
    for table in _SOURCES:
        for action in _EVENTS:
            name = f'capture_placement_{table}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.drop_table('screen_profile_placement_activation')
    op.drop_table('screen_profile_placement_rows')
    op.drop_table('screen_profile_placements')
    op.execute('DROP FUNCTION screen_placement_pair(integer, integer)')
    op.execute("DELETE FROM read_model_source_revisions WHERE scope LIKE 'screen_placement_%'")

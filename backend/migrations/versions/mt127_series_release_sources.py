"""Version native series release and Show binding inputs independently."""

from alembic import op

from migrations.versions.mt110_series_detail_sources import _ACTIONS, changed


revision = 'mt127_series_release_sources'
down_revision = 'mt126_home_activity_receipts'
branch_labels = depends_on = None

_PARENT = ('media_type', 'tmdb_id', 'tvdb_id', 'tvdb_air_schedule',
           *(f"tmdb_data -> '{key}'" for key in ('tracking_catalogue_provider', 'source', 'tracking_episode_ids',
                                                'tracking_import_episode_media_ids')))
_EPISODE = ('media_type', 'show_id', 'season_number', 'episode_number', 'release_date', 'tmdb_id', 'tvdb_id',
            "tmdb_data -> 'tracking_import_released'")
_SHOW = ('tmdb_id', 'tvdb_id', 'canonical_source')


def _media_sources(action):
    deleted = ('true' if action == 'DELETE' else
               "NOT EXISTS (SELECT 1 FROM after_rows a WHERE a.id = p.id AND a.media_type = 'series')")
    return f'''
        WITH parents AS ({changed(_PARENT, action)}), episodes AS ({changed(_EPISODE, action)})
        SELECT 'series_release_media' AS scope, p.id::bigint AS id, {deleted} AS deleted
        FROM parents p WHERE p.media_type = 'series'
        UNION
        SELECT 'series_release_episodes', e.show_id::bigint, false
        FROM episodes e WHERE e.media_type = 'episode' AND e.show_id IS NOT NULL AND e.season_number > 0
        ORDER BY scope, id
    '''


def _show_sources(action):
    return f'''
        WITH shows AS ({changed(_SHOW, action)})
        SELECT 'series_release_tmdb' AS scope, tmdb_id::bigint AS id, false AS deleted
        FROM shows WHERE tmdb_id IS NOT NULL
        UNION
        SELECT 'series_release_tvdb', tvdb_id::bigint, false
        FROM shows WHERE tvdb_id IS NOT NULL
        ORDER BY scope, id
    '''


_TABLES = {'media': _media_sources, 'shows': _show_sources}


def upgrade():
    for table, sources in _TABLES.items():
        for action, (refs, _, _) in _ACTIONS.items():
            name = f'series_release_{table}_{action.lower()}'
            op.execute(f'''
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                DECLARE source record;
                BEGIN
                    FOR source IN ({sources(action)}) LOOP
                        PERFORM read_model_bump_source(source.scope, source.id, source.deleted);
                    END LOOP;
                    RETURN NULL;
                END;
                $$
            ''')
            op.execute(f'''
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {refs}
                    FOR EACH STATEMENT EXECUTE FUNCTION {name}()
            ''')


def downgrade():
    for table in _TABLES:
        for action in _ACTIONS:
            name = f'series_release_{table}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'series_release'")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope IN "
               "('series_release_media', 'series_release_episodes', 'series_release_tmdb', 'series_release_tvdb')")

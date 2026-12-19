"""Version the local inputs of series first screens and native season projections."""

from alembic import op


revision = 'mt110_series_detail_sources'
down_revision = 'mt109_movie_detail_sources'
branch_labels = depends_on = None

_ACTIONS = {
    'INSERT': ('NEW TABLE AS after_rows', '', 'after_rows'),
    'DELETE': ('OLD TABLE AS before_rows', 'before_rows', ''),
    'UPDATE': ('OLD TABLE AS before_rows NEW TABLE AS after_rows', 'before_rows', 'after_rows'),
}

_MEDIA = ('media_type', 'tmdb_id', 'tvdb_id', 'imdb_id', 'title', 'original_title', 'overview',
          'poster_path', 'backdrop_path', 'release_date', 'runtime', 'tmdb_rating', 'imdb_rating',
          'rt_critic_score', 'rt_audience_score', 'tagline', 'status', 'adult',
          "tmdb_data - ARRAY['tracking_catalogue_refreshed_at', 'tracking_episode_ids', "
          "'tracking_episode_details_version', 'tracking_tvdb_airtime_checked', "
          "'tracking_import_episode_media_ids', 'tracking_special_episode_ids', 'tracking_tmdb_overview']")
_EPISODE = ('media_type', 'show_id', 'season_number', 'episode_number', 'title', 'release_date',
            'runtime', 'poster_path', 'tmdb_id', 'tvdb_id', "tmdb_data -> 'tracking_import_released'",
            "tmdb_data -> 'still_path'")
_RELATED = {
    'catalogue_metadata_snapshots': ('entity_id', 'series_snapshots',
        ('entity_id', 'provider', 'kind', 'payload', 'coverage', 'fetched_at', 'expires_at')),
    'catalogue_credits': ('work_id', 'series_credits', ('work_id', 'contributor_id', 'role', 'role_label',
        'character_label', 'character_image_url', 'screen_character_id', 'provider', 'position', 'attributes')),
    'catalogue_identities': (None, None, ('entity_id', 'namespace', 'external_id')),
}


def changed(fields, action):
    if action != 'UPDATE':
        return 'SELECT * FROM ' + (_ACTIONS[action][1] or _ACTIONS[action][2])
    before = ', '.join(f'b.{field}' for field in fields)
    after = ', '.join(f'a.{field}' for field in fields)
    predicate = f'ROW({before}) IS DISTINCT FROM ROW({after})'
    return f'''
        SELECT b.* FROM before_rows b LEFT JOIN after_rows a USING (id) WHERE {predicate}
        UNION ALL
        SELECT a.* FROM after_rows a LEFT JOIN before_rows b USING (id) WHERE {predicate}
    '''


def media_sources(action):
    if action == 'DELETE':
        deleted = 'true'
    else:
        deleted = "NOT EXISTS (SELECT 1 FROM after_rows a WHERE a.id = c.id AND a.media_type = 'series')"
    return f'''
        WITH titles AS ({changed(_MEDIA, action)}), episodes AS ({changed(_EPISODE, action)})
        SELECT 'series_media' AS scope, c.id::bigint AS id, {deleted} AS deleted
        FROM titles c WHERE c.media_type = 'series'
        UNION
        SELECT 'series_episode_rows', (e.show_id::bigint << 32) + e.season_number, false
        FROM episodes e WHERE e.media_type = 'episode' AND e.show_id IS NOT NULL AND e.season_number > 0
        ORDER BY scope, id
    '''


def related_sources(table, action):
    parent, scope, fields = _RELATED[table]
    if parent:
        query = f'''
            SELECT DISTINCT '{scope}' AS scope, entity.id::bigint AS id, false AS deleted
            FROM changes JOIN catalogue_entities entity ON entity.id = changes.{parent}
            WHERE entity.kind = 'series'
        '''
    else:
        query = '''
            SELECT DISTINCT namespace AS scope,
                CASE WHEN external_id ~ '^[0-9]{1,10}$' THEN external_id::bigint END AS id,
                false AS deleted
            FROM changes WHERE namespace IN ('tmdb.series', 'tvdb.series') AND external_id ~ '^[0-9]{1,10}$'
        '''
    return f'WITH changes AS ({changed(fields, action)}) {query} ORDER BY scope, id'


def upgrade():
    for index, table in enumerate(('media', *_RELATED)):
        for action, (refs, _, _) in _ACTIONS.items():
            name = f'series_detail_sources_{index}_{action.lower()}'
            sources = media_sources(action) if table == 'media' else related_sources(table, action)
            op.execute(f'''
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                DECLARE source record;
                BEGIN
                    FOR source IN ({sources}) LOOP
                        PERFORM read_model_bump_source(source.scope, source.id, source.deleted);
                    END LOOP;
                    RETURN NULL;
                END;
                $$;
            ''')
            op.execute(f'''
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {refs}
                    FOR EACH STATEMENT EXECUTE FUNCTION {name}();
            ''')


def downgrade():
    for index, table in enumerate(('media', *_RELATED)):
        for action in _ACTIONS:
            name = f'series_detail_sources_{index}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace IN ('series_detail', 'series_season')")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope IN ('series_media', 'series_episode_rows', "
               "'series_snapshots', 'series_credits', 'tmdb.series', 'tvdb.series')")

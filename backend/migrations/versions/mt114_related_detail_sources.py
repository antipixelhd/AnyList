"""Version relationship inputs by endpoint, group, binding and native screen ID."""

from alembic import op


revision = 'mt114_related_detail_sources'
down_revision = 'mt113_game_dlc_cards'
branch_labels = depends_on = None

_EVENTS = {
    'INSERT': 'NEW TABLE AS after_rows',
    'DELETE': 'OLD TABLE AS before_rows',
    'UPDATE': 'OLD TABLE AS before_rows NEW TABLE AS after_rows',
}
_SOURCES = {
    'catalogue_relationships': (
        'id, source_id, target_id, relation, provider, attributes', '',
        """SELECT 'related_graph' AS scope, source_id::bigint AS id FROM changes
           UNION SELECT 'related_graph', target_id::bigint FROM changes""",
    ),
    'catalogue_identities': (
        'id, entity_id, namespace, external_id', '',
        """SELECT 'related_links' AS scope, entity_id::bigint AS id FROM changes
           UNION SELECT 'related_native_' || namespace, external_id::bigint FROM changes
           WHERE namespace IN ('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series')
           AND external_id ~ '^[0-9]{1,10}$'""",
    ),
    'catalogue_legacy_links': (
        'media_id, entity_id', '',
        """SELECT 'related_links' AS scope, entity_id::bigint AS id FROM changes""",
    ),
    'media': (
        """id, media_type, tmdb_id, tvdb_id, runtime, adult, tmdb_data -> 'runtime',
            tmdb_data -> 'genres', tmdb_data -> 'vote_count', tmdb_data -> 'adult',
            tmdb_data -> 'origin_country', tmdb_data -> 'original_language',
            tmdb_data -> 'production_countries'""",
        "WHERE media_type IN ('movie', 'series') AND (tmdb_id IS NOT NULL OR tvdb_id IS NOT NULL)",
        """SELECT 'related_tmdb_' || media_type::text AS scope, tmdb_id::bigint AS id
           FROM changes WHERE tmdb_id IS NOT NULL
           UNION SELECT 'related_tvdb_' || media_type::text, tvdb_id::bigint
           FROM changes WHERE tvdb_id IS NOT NULL""",
    ),
}


def _changes(columns, where, action):
    before = f'SELECT {columns} FROM before_rows {where}'
    after = f'SELECT {columns} FROM after_rows {where}'
    if action == 'INSERT':
        return after
    if action == 'DELETE':
        return before
    return f'({before} EXCEPT {after}) UNION ALL ({after} EXCEPT {before})'


def upgrade():
    for index, (table, (columns, where, sources)) in enumerate(_SOURCES.items()):
        for action, transition in _EVENTS.items():
            name = f'related_detail_sources_{index}_{action.lower()}'
            changes = _changes(columns, where, action)
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM read_model_bump_source(source.scope, source.id, false)
                    FROM (
                        WITH changes AS ({changes})
                        SELECT DISTINCT scope, id FROM ({sources}) AS keys ORDER BY scope, id
                    ) source;
                    RETURN NULL;
                END;
                $$;
            """)
            op.execute(f"""
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {transition}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}();
            """)


def downgrade():
    for index, table in enumerate(_SOURCES):
        for action in _EVENTS:
            name = f'related_detail_sources_{index}_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace IN ('screen_related', 'game_related')")
    op.execute("""DELETE FROM read_model_source_revisions WHERE scope IN (
        'related_graph', 'related_links', 'related_tmdb_movie', 'related_tmdb_series',
        'related_tvdb_movie', 'related_tvdb_series',
        'related_native_tmdb.movie', 'related_native_tmdb.series',
        'related_native_tvdb.movie', 'related_native_tvdb.series')""")

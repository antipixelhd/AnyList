"""Track the local display inputs of a prepared game detail document."""

from alembic import op

revision = 'mt111_game_detail_sources'
down_revision = 'mt110_series_detail_sources'
branch_labels = None
depends_on = None

_SOURCES = {
    'catalogue_entities': ('id', 'id', "changes.kind = 'game'", ('protected_fields',)),
    'catalogue_credits': ('id', 'work_id', 'true', (
        'work_id', 'contributor_id', 'provider', 'role', 'role_label', 'position', 'character_label',
        'character_image_url', 'screen_character_id', 'scope', "attributes -> 'languages'",
        "attributes -> 'game_role'", "attributes -> 'uncredited'", "attributes -> 'source_active'",
    )),
    'catalogue_character_appearances': ('id', 'work_id', 'true', ('work_id', 'character_id', 'provider')),
    'catalogue_character_performances': ('id', 'work_id', 'true', (
        'work_id', 'credit_id', 'appearance_id', 'language', 'source',
    )),
    'catalogue_game_releases': ('entity_id', 'work_id', "changes.platform_namespace = 'igdb.platform'", (
        'entity_id', 'work_id', 'platform_namespace', 'platform_id', 'platform_name', 'region', 'release_date',
    )),
    'catalogue_metadata_snapshots': ('id', 'entity_id', "changes.kind NOT LIKE 'game_credit%' "
        "AND changes.kind <> 'game_binding_review' AND changes.payload ?| ARRAY['images','homepage','budget','revenue','url']", (
        'entity_id', 'provider', 'kind', 'fetched_at', "payload -> 'images'", "payload -> 'homepage'",
        "payload -> 'budget'", "payload -> 'revenue'", "payload -> 'url'",
    )),
}
_TRANSITIONS = {'insert': ('NEW TABLE AS new_rows', ('new_rows',)),
                'update': ('OLD TABLE AS old_rows NEW TABLE AS new_rows', ('old_rows', 'new_rows')),
                'delete': ('OLD TABLE AS old_rows', ('old_rows',))}


def upgrade():
    for index, (table, (key, owner, predicate, fields)) in enumerate(_SOURCES.items()):
        for action, (refs, rows) in _TRANSITIONS.items():
            name = f'game_detail_source_{index}_{action}'
            if action == 'update':
                before = ', '.join(f'b.{field}' for field in fields)
                after = ', '.join(f'a.{field}' for field in fields)
                changed = ' UNION ALL '.join(
                    f'SELECT {alias}.* FROM {alias_table} {alias} LEFT JOIN {other_table} {other_alias} USING ({key})'
                    f' WHERE ROW({before}) IS DISTINCT FROM ROW({after})'
                    for alias_table, alias, other_table, other_alias in (
                        ('old_rows', 'b', 'new_rows', 'a'), ('new_rows', 'a', 'old_rows', 'b')))
            else:
                changed = f'SELECT * FROM {rows[0]}'
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                DECLARE game_id integer;
                BEGIN
                    FOR game_id IN
                        WITH changes AS ({changed})
                        SELECT DISTINCT work.id FROM changes
                        JOIN catalogue_entities work ON work.id = changes.{owner}
                        WHERE work.kind = 'game' AND ({predicate}) ORDER BY work.id
                    LOOP
                        PERFORM read_model_bump_source('game_detail_display', game_id, false);
                    END LOOP;
                    RETURN NULL;
                END;
                $$
            """)
            op.execute(f"""
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {refs}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}()
            """)


def downgrade():
    for index, table in enumerate(_SOURCES):
        for action in _TRANSITIONS:
            name = f'game_detail_source_{index}_{action}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'game_detail'")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope = 'game_detail_display'")

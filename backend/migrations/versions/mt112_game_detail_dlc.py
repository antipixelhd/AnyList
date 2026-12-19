"""Invalidate prepared DLC hints when playable-child eligibility changes."""

from alembic import op

revision = 'mt112_game_detail_dlc'
down_revision = 'mt111_game_detail_sources'
branch_labels = None
depends_on = None

_RELATIONS = "relation IN ('dlc', 'expansion') AND attributes ->> 'source_active' IS DISTINCT FROM 'false'"
_EDGE_TRIGGERS = {
    'insert': ('NEW TABLE AS new_rows', 'SELECT * FROM new_rows'),
    'delete': ('OLD TABLE AS old_rows', 'SELECT * FROM old_rows'),
    'update': ('OLD TABLE AS old_rows NEW TABLE AS new_rows', """
        SELECT b.* FROM old_rows b LEFT JOIN new_rows a USING (id)
        WHERE (b.source_id, b.target_id, b.relation, b.attributes ->> 'source_active')
           IS DISTINCT FROM (a.source_id, a.target_id, a.relation, a.attributes ->> 'source_active')
        UNION ALL
        SELECT a.* FROM new_rows a LEFT JOIN old_rows b USING (id)
        WHERE (b.source_id, b.target_id, b.relation, b.attributes ->> 'source_active')
           IS DISTINCT FROM (a.source_id, a.target_id, a.relation, a.attributes ->> 'source_active')
    """),
}


def upgrade():
    for action, (refs, changes) in _EDGE_TRIGGERS.items():
        name = f'game_detail_dlc_edge_{action}'
        op.execute(f"""
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM read_model_bump_source('game_detail_dlc', parent.target_id, false)
                FROM (
                    WITH changed AS (
                        SELECT source_id, target_id FROM ({changes}) edge WHERE {_RELATIONS}
                    )
                    SELECT target_id FROM changed
                    UNION
                    SELECT target_id FROM catalogue_relationships
                    WHERE {_RELATIONS} AND source_id IN (SELECT source_id FROM changed)
                ) parent ORDER BY parent.target_id;
                RETURN NULL;
            END;
            $$;
        """)
        op.execute(f"""
            CREATE TRIGGER {name} AFTER {action} ON catalogue_relationships REFERENCING {refs}
            FOR EACH STATEMENT EXECUTE FUNCTION {name}();
        """)
    op.execute(f"""
        CREATE FUNCTION game_detail_dlc_child_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('game_detail_dlc', parent.target_id, false)
            FROM (
                SELECT DISTINCT target_id FROM catalogue_relationships
                WHERE {_RELATIONS} AND source_id IN (
                    SELECT a.id FROM old_rows b JOIN new_rows a USING (id)
                    WHERE (b.kind, b.name, b.attributes ->> 'game_class')
                       IS DISTINCT FROM (a.kind, a.name, a.attributes ->> 'game_class')
                )
            ) parent ORDER BY parent.target_id;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER game_detail_dlc_child_update AFTER UPDATE ON catalogue_entities
        REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
        FOR EACH STATEMENT EXECUTE FUNCTION game_detail_dlc_child_update();
    """)


def downgrade():
    op.execute('DROP TRIGGER game_detail_dlc_child_update ON catalogue_entities')
    op.execute('DROP FUNCTION game_detail_dlc_child_update()')
    for action in _EDGE_TRIGGERS:
        name = f'game_detail_dlc_edge_{action}'
        op.execute(f'DROP TRIGGER {name} ON catalogue_relationships')
        op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'game_detail' AND schema_version = 2")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope = 'game_detail_dlc'")

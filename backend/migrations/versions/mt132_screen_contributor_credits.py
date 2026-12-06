"""Version canonical person filmographies when screen credits or aliases change."""

from alembic import op

revision = 'mt132_screen_contributor_credits'
down_revision = 'mt131_character_observation'
branch_labels = depends_on = None

_ACTIONS = {
    'INSERT': ('NEW TABLE AS new_credits', 'SELECT * FROM new_credits'),
    'DELETE': ('OLD TABLE AS old_credits', 'SELECT * FROM old_credits'),
    'UPDATE': ('OLD TABLE AS old_credits NEW TABLE AS new_credits', '''
        SELECT before.* FROM old_credits before LEFT JOIN new_credits after USING (id)
        WHERE (before.work_id, before.contributor_id, before.role, before.role_label, before.character_label)
          IS DISTINCT FROM (after.work_id, after.contributor_id, after.role, after.role_label, after.character_label)
        UNION ALL
        SELECT after.* FROM new_credits after LEFT JOIN old_credits before USING (id)
        WHERE (before.work_id, before.contributor_id, before.role, before.role_label, before.character_label)
          IS DISTINCT FROM (after.work_id, after.contributor_id, after.role, after.role_label, after.character_label)
    '''),
}


def upgrade():
    for action, (refs, changes) in _ACTIONS.items():
        name = f'screen_contributor_credits_{action.lower()}'
        op.execute(f'''
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO read_model_source_revisions(scope, source_id, revision)
                SELECT DISTINCT 'screen_contributor', changed.contributor_id, 1
                FROM ({changes}) changed
                ORDER BY 2
                ON CONFLICT (scope, source_id) DO UPDATE
                  SET revision = read_model_source_revisions.revision + 1;
                RETURN NULL;
            END;
            $$;
        ''')
        op.execute(f'''
            CREATE TRIGGER {name} AFTER {action} ON catalogue_credits REFERENCING {refs}
            FOR EACH STATEMENT EXECUTE FUNCTION {name}();
        ''')
    op.execute('''
        CREATE FUNCTION screen_contributor_entity_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.kind <> NEW.kind AND (OLD.kind IN ('movie', 'series') OR NEW.kind IN ('movie', 'series')) THEN
                PERFORM read_model_bump_source('screen_contributor_work_kinds', 0, false);
            END IF;
            INSERT INTO read_model_source_revisions(scope, source_id, revision)
            SELECT 'screen_contributor', id, 1 FROM (
                SELECT coalesce(OLD.canonical_person_id, OLD.id) AS id
                WHERE OLD.canonical_person_id IS DISTINCT FROM NEW.canonical_person_id
                UNION
                SELECT coalesce(NEW.canonical_person_id, NEW.id)
                WHERE OLD.canonical_person_id IS DISTINCT FROM NEW.canonical_person_id
                UNION
                SELECT coalesce(OLD.canonical_company_id, OLD.id)
                WHERE OLD.canonical_company_id IS DISTINCT FROM NEW.canonical_company_id
                UNION
                SELECT coalesce(NEW.canonical_company_id, NEW.id)
                WHERE OLD.canonical_company_id IS DISTINCT FROM NEW.canonical_company_id
            ) affected ORDER BY id
            ON CONFLICT (scope, source_id) DO UPDATE
              SET revision = read_model_source_revisions.revision + 1;
            RETURN NULL;
        END;
        $$;
    ''')
    op.execute('''
        CREATE TRIGGER screen_contributor_entity_change
        AFTER UPDATE OF canonical_person_id, canonical_company_id, kind ON catalogue_entities FOR EACH ROW
        WHEN ((OLD.canonical_person_id, OLD.canonical_company_id, OLD.kind)
            IS DISTINCT FROM (NEW.canonical_person_id, NEW.canonical_company_id, NEW.kind))
        EXECUTE FUNCTION screen_contributor_entity_change();
    ''')


def downgrade():
    op.execute('DROP TRIGGER screen_contributor_entity_change ON catalogue_entities')
    op.execute('DROP FUNCTION screen_contributor_entity_change()')
    for action in _ACTIONS:
        name = f'screen_contributor_credits_{action.lower()}'
        op.execute(f'DROP TRIGGER {name} ON catalogue_credits')
        op.execute(f'DROP FUNCTION {name}()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'screen_contributor'")
    op.execute("DELETE FROM read_model_source_revisions WHERE scope IN ('screen_contributor', 'screen_contributor_work_kinds')")

"""Track the local source groups used by prepared movie details."""

from alembic import op


revision = 'mt109_movie_detail_sources'
down_revision = 'mt108_read_model_foundation'
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE FUNCTION movie_detail_snapshot_revision() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            previous_id integer;
            current_id integer;
            source_id integer;
        BEGIN
            IF TG_OP <> 'INSERT' THEN previous_id := OLD.entity_id; END IF;
            IF TG_OP <> 'DELETE' THEN current_id := NEW.entity_id; END IF;
            FOR source_id IN SELECT id FROM catalogue_entities
                WHERE kind = 'movie' AND id IN (previous_id, current_id) ORDER BY id
            LOOP
                PERFORM read_model_bump_source('movie_snapshots', source_id, false);
            END LOOP;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER movie_detail_snapshot_membership AFTER INSERT OR DELETE ON catalogue_metadata_snapshots
            FOR EACH ROW EXECUTE FUNCTION movie_detail_snapshot_revision()
    """)
    op.execute("""
        CREATE TRIGGER movie_detail_snapshot_content AFTER UPDATE OF entity_id, provider, kind, payload,
            coverage, fetched_at, expires_at ON catalogue_metadata_snapshots FOR EACH ROW
        WHEN ((OLD.entity_id, OLD.provider, OLD.kind, OLD.payload, OLD.coverage, OLD.fetched_at, OLD.expires_at)
            IS DISTINCT FROM
            (NEW.entity_id, NEW.provider, NEW.kind, NEW.payload, NEW.coverage, NEW.fetched_at, NEW.expires_at))
        EXECUTE FUNCTION movie_detail_snapshot_revision();
    """)
    op.execute("""
        CREATE FUNCTION movie_detail_identity_revision() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            previous_namespace text;
            previous_id text;
            current_namespace text;
            current_id text;
            mapping record;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                previous_namespace := OLD.namespace;
                previous_id := OLD.external_id;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                current_namespace := NEW.namespace;
                current_id := NEW.external_id;
            END IF;
            FOR mapping IN (
                SELECT DISTINCT namespace, external_id
                FROM (VALUES (previous_namespace, previous_id), (current_namespace, current_id))
                    AS change(namespace, external_id)
                WHERE namespace IN ('tmdb.movie', 'tvdb.movie') AND external_id ~ '^[0-9]{1,10}$'
                ORDER BY namespace, external_id
            ) LOOP
                PERFORM read_model_bump_source(mapping.namespace, mapping.external_id::bigint, false);
            END LOOP;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER movie_detail_identity_membership AFTER INSERT OR DELETE ON catalogue_identities
            FOR EACH ROW EXECUTE FUNCTION movie_detail_identity_revision()
    """)
    op.execute("""
        CREATE TRIGGER movie_detail_identity_change AFTER UPDATE OF entity_id, namespace, external_id
            ON catalogue_identities FOR EACH ROW
        WHEN ((OLD.entity_id, OLD.namespace, OLD.external_id)
            IS DISTINCT FROM (NEW.entity_id, NEW.namespace, NEW.external_id))
        EXECUTE FUNCTION movie_detail_identity_revision();
    """)
    credit_columns = ('work_id, contributor_id, role, role_label, character_label, character_image_url, '
                      'screen_character_id, provider, position, attributes')
    for action, changes, references in (
        ('INSERT', 'SELECT * FROM new_credits', 'NEW TABLE AS new_credits'),
        ('DELETE', 'SELECT * FROM old_credits', 'OLD TABLE AS old_credits'),
        ('UPDATE', f"""
            SELECT before.* FROM old_credits before LEFT JOIN new_credits after USING (id)
            WHERE ROW({', '.join('before.' + col for col in credit_columns.split(', '))})
              IS DISTINCT FROM ROW({', '.join('after.' + col for col in credit_columns.split(', '))})
            UNION ALL
            SELECT after.* FROM new_credits after LEFT JOIN old_credits before USING (id)
            WHERE ROW({', '.join('before.' + col for col in credit_columns.split(', '))})
              IS DISTINCT FROM ROW({', '.join('after.' + col for col in credit_columns.split(', '))})
        """, 'OLD TABLE AS old_credits NEW TABLE AS new_credits'),
    ):
        name = f'movie_detail_credits_{action.lower()}'
        op.execute(f"""
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE source record;
            BEGIN
                FOR source IN (
                    WITH changed AS ({changes})
                    SELECT 'movie_credits' AS scope, work.id AS id FROM changed
                        JOIN catalogue_entities work ON work.id = changed.work_id AND work.kind = 'movie'
                    UNION
                    SELECT 'cast_character', screen_character_id FROM changed
                        WHERE screen_character_id IS NOT NULL AND character_image_url LIKE 'https://%'
                    ORDER BY scope, id
                ) LOOP
                    PERFORM read_model_bump_source(source.scope, source.id, false);
                END LOOP;
                RETURN NULL;
            END;
            $$;
        """)
        op.execute(f"""
            CREATE TRIGGER {name} AFTER {action} ON catalogue_credits REFERENCING {references}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}();
        """)


def downgrade():
    for action in ('insert', 'delete', 'update'):
        name = f'movie_detail_credits_{action}'
        op.execute(f'DROP TRIGGER {name} ON catalogue_credits')
        op.execute(f'DROP FUNCTION {name}()')
    for trigger in ('membership', 'change'):
        op.execute(f'DROP TRIGGER movie_detail_identity_{trigger} ON catalogue_identities')
    for trigger in ('membership', 'content'):
        op.execute(f'DROP TRIGGER movie_detail_snapshot_{trigger} ON catalogue_metadata_snapshots')
    op.execute('DROP FUNCTION movie_detail_identity_revision()')
    op.execute('DROP FUNCTION movie_detail_snapshot_revision()')
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'movie_detail'")

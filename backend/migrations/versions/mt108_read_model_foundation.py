"""Version local sources and store rebuildable shared read models."""

from alembic import op


revision = 'mt108_read_model_foundation'
down_revision = 'mt107_fixed_discovery_floors'
branch_labels = depends_on = None

# Watch content and identity. Clock-only writes leave content revisions intact.
SOURCES = {
    'media': ('media', 'id', True, (
        'id', 'media_type', 'tmdb_id', 'tvdb_id', 'imdb_id', 'title', 'original_title',
        'overview', 'poster_path', 'backdrop_path', 'release_date', 'runtime', 'tmdb_rating',
        'imdb_rating', 'rt_critic_score', 'rt_audience_score', 'tagline', 'status', 'tmdb_data',
        'tvdb_air_schedule', 'adult', 'show_id', 'season_number', 'episode_number',
    )),
    'catalogue_entities': ('entity', 'id', True, (
        'id', 'kind', 'name', 'description', 'image_url', 'attributes', 'field_sources',
        'canonical_person_id', 'canonical_company_id',
    )),
    'catalogue_legacy_links': ('media_link', 'media_id', False, ('media_id', 'entity_id')),
}


def upgrade():
    op.execute("""
        CREATE TABLE read_model_source_revisions (
            scope text NOT NULL,
            source_id bigint NOT NULL,
            revision bigint NOT NULL DEFAULT 0,
            deleted boolean NOT NULL DEFAULT false,
            PRIMARY KEY (scope, source_id)
        )
    """)
    op.execute("""
        CREATE TABLE read_model_documents (
            namespace text NOT NULL,
            identity text NOT NULL,
            variant text NOT NULL,
            schema_version integer NOT NULL,
            revision bigint NOT NULL DEFAULT 1,
            payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
            dependencies jsonb NOT NULL CHECK (jsonb_typeof(dependencies) = 'array'),
            PRIMARY KEY (namespace, identity, variant, schema_version)
        )
    """)
    op.execute("""
        CREATE FUNCTION read_model_bump_source(p_scope text, p_id bigint, p_deleted boolean)
        RETURNS void LANGUAGE sql AS $$
            INSERT INTO read_model_source_revisions (scope, source_id, revision, deleted)
            VALUES (p_scope, p_id, 1, p_deleted)
            ON CONFLICT (scope, source_id) DO UPDATE
              SET revision = read_model_source_revisions.revision + 1,
                  deleted = EXCLUDED.deleted;
        $$;
    """)
    op.execute("""
        CREATE FUNCTION read_model_capture_source() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            old_key bigint;
            new_key bigint;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                IF TG_ARGV[1] = 'media_id' THEN
                    old_key := OLD.media_id;
                ELSE
                    old_key := OLD.id;
                END IF;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                IF TG_ARGV[1] = 'media_id' THEN
                    new_key := NEW.media_id;
                ELSE
                    new_key := NEW.id;
                END IF;
            END IF;
            IF old_key IS NOT NULL AND old_key IS DISTINCT FROM new_key THEN
                PERFORM read_model_bump_source(TG_ARGV[0], old_key, TG_ARGV[2]::boolean);
            END IF;
            IF new_key IS NOT NULL THEN
                PERFORM read_model_bump_source(TG_ARGV[0], new_key, false);
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    for table, (scope, key, required, columns) in SOURCES.items():
        args = f"('{scope}', '{key}', '{str(required).lower()}')"
        op.execute(f"""
            CREATE TRIGGER read_model_source_membership
            AFTER INSERT OR DELETE ON {table} FOR EACH ROW
            EXECUTE FUNCTION read_model_capture_source{args}
        """)
        before = ', '.join(f'OLD.{field}' for field in columns)
        after = ', '.join(f'NEW.{field}' for field in columns)
        op.execute(f"""
            CREATE TRIGGER read_model_source_update
            AFTER UPDATE OF {', '.join(columns)} ON {table} FOR EACH ROW
            WHEN (({before}) IS DISTINCT FROM ({after}))
            EXECUTE FUNCTION read_model_capture_source{args}
        """)


def downgrade():
    for table in SOURCES:
        op.execute(f'DROP TRIGGER read_model_source_update ON {table}')
        op.execute(f'DROP TRIGGER read_model_source_membership ON {table}')
    op.execute('DROP FUNCTION read_model_capture_source()')
    op.execute('DROP FUNCTION read_model_bump_source(text, bigint, boolean)')
    op.drop_table('read_model_documents')
    op.drop_table('read_model_source_revisions')

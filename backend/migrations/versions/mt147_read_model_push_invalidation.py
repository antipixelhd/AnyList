"""Push-invalidate read model documents on source revision changes and index screen contributor JSONB."""

from alembic import op

revision = "mt147_read_model_push_invalidation"
down_revision = "mt146_worker_queue_signals"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """
        ALTER TABLE read_model_documents
            ADD COLUMN IF NOT EXISTS stale boolean NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS deleted boolean NOT NULL DEFAULT false
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS read_model_document_dependencies (
            scope text NOT NULL,
            source_id bigint NOT NULL,
            namespace text NOT NULL,
            identity text NOT NULL,
            variant text NOT NULL,
            schema_version integer NOT NULL,
            PRIMARY KEY (scope, source_id, namespace, identity, variant, schema_version),
            FOREIGN KEY (namespace, identity, variant, schema_version)
                REFERENCES read_model_documents (namespace, identity, variant, schema_version)
                ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_read_model_doc_deps_doc
        ON read_model_document_dependencies (namespace, identity, variant, schema_version)
        """
    )
    op.execute(
        """
        INSERT INTO read_model_document_dependencies (
            scope, source_id, namespace, identity, variant, schema_version
        )
        SELECT DISTINCT dep.scope, dep.source_id, d.namespace, d.identity, d.variant, d.schema_version
        FROM read_model_documents d
        CROSS JOIN LATERAL jsonb_to_recordset(d.dependencies) AS dep(scope text, source_id bigint, revision bigint)
        ON CONFLICT DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE read_model_documents d
        SET stale = coalesce(v.stale, false),
            deleted = coalesce(v.deleted, false)
        FROM (
            SELECT doc.namespace, doc.identity, doc.variant, doc.schema_version,
                   bool_or(coalesce(src.revision, 0) <> dep.revision) AS stale,
                   bool_or(coalesce(src.deleted, false)) AS deleted
            FROM read_model_documents doc
            CROSS JOIN LATERAL jsonb_to_recordset(doc.dependencies) AS dep(scope text, source_id bigint, revision bigint)
            LEFT JOIN read_model_source_revisions src USING (scope, source_id)
            GROUP BY doc.namespace, doc.identity, doc.variant, doc.schema_version
        ) v
        WHERE (d.namespace, d.identity, d.variant, d.schema_version)
            = (v.namespace, v.identity, v.variant, v.schema_version)
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION read_model_invalidate_documents()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE read_model_documents AS doc
            SET stale = true,
                deleted = doc.deleted OR changed.deleted
            FROM (
                SELECT dep.namespace, dep.identity, dep.variant, dep.schema_version,
                       bool_or(b.deleted) AS deleted
                FROM bumped b
                JOIN read_model_document_dependencies dep
                  ON dep.scope = b.scope AND dep.source_id = b.source_id
                WHERE b.revision > 0 OR b.deleted
                GROUP BY dep.namespace, dep.identity, dep.variant, dep.schema_version
            ) AS changed
            WHERE doc.namespace = changed.namespace
              AND doc.identity = changed.identity
              AND doc.variant = changed.variant
              AND doc.schema_version = changed.schema_version
              AND (NOT doc.stale OR (changed.deleted AND NOT doc.deleted));
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_read_model_invalidate_insert ON read_model_source_revisions")
    op.execute(
        """
        CREATE TRIGGER trg_read_model_invalidate_insert
        AFTER INSERT ON read_model_source_revisions
        REFERENCING NEW TABLE AS bumped
        FOR EACH STATEMENT
        EXECUTE FUNCTION read_model_invalidate_documents()
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_read_model_invalidate_update ON read_model_source_revisions")
    op.execute(
        """
        CREATE TRIGGER trg_read_model_invalidate_update
        AFTER UPDATE ON read_model_source_revisions
        REFERENCING NEW TABLE AS bumped
        FOR EACH STATEMENT
        EXECUTE FUNCTION read_model_invalidate_documents()
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_media_tmdb_created_by_gin
        ON media USING gin ((tmdb_data -> 'created_by') jsonb_path_ops)
        WHERE media_type IN ('movie', 'series')
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_media_tmdb_production_companies_gin
        ON media USING gin ((tmdb_data -> 'production_companies') jsonb_path_ops)
        WHERE media_type IN ('movie', 'series')
        """
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_media_tmdb_production_companies_gin")
    op.execute("DROP INDEX IF EXISTS ix_media_tmdb_created_by_gin")
    op.execute("DROP TRIGGER IF EXISTS trg_read_model_invalidate_update ON read_model_source_revisions")
    op.execute("DROP TRIGGER IF EXISTS trg_read_model_invalidate_insert ON read_model_source_revisions")
    op.execute("DROP FUNCTION IF EXISTS read_model_invalidate_documents()")
    op.execute("DROP TABLE IF EXISTS read_model_document_dependencies")
    op.execute(
        """
        ALTER TABLE read_model_documents
            DROP COLUMN IF EXISTS deleted,
            DROP COLUMN IF EXISTS stale
        """
    )

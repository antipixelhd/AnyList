"""Fence only the catalogue fields consumed by each prepared projection."""

from alembic import op

revision = 'mt150_read_model_field_scopes'
down_revision = 'mt149_snapshot_awards_idx'
branch_labels = depends_on = None

_POLICY = ('adult', 'genre_ids', 'genres', 'origin_country', 'original_language', 'production_countries', 'runtime')
_GAME = ('game_class', 'mobile_only', 'platforms', 'game_type', 'ports', 'themes')
# Keep these aligned with media_details, screen_primary, game_artwork,
# media_related and contributor_read_model._WORK_FIELDS respectively.
_PROJECTIONS = {
    'entity_display': (('name', 'image_url', 'canonical_person_id', 'canonical_company_id'), ()),
    'title_display': (('name', 'image_url', 'description'), (
        *_POLICY, 'release_date', 'countries', 'budget', 'revenue', 'vote_average',
        'episode_run_time', 'status', 'tagline', 'season_count', 'episode_count')),
    'game_display': (('name', 'description', 'image_url', 'protected_fields', "field_sources -> 'attributes.release_date'"), (
        *_GAME, 'adult', 'artwork', 'scene_artwork', 'artwork_policy_version', 'steamgriddb_hero',
        'backdrop_path', 'posters', 'genres', 'countries', 'release_date', 'release_date_precision',
        'release_date_projection', 'release_quarter')),
    'related_card': (('name', 'image_url'), (
        *_POLICY, *_GAME, 'release_date', 'imdb_votes', 'imdb', 'vote_count')),
}
_SCOPES = ', '.join(f"'{scope}'" for scope in _PROJECTIONS)


def _projection_change(scope, fields, attributes):
    def row(alias):
        columns = [f'{alias}.{field}' for field in fields]
        columns.extend(f"{alias}.attributes -> '{field}'" for field in attributes)
        return 'ROW(' + ', '.join(columns) + ')'

    kinds = {
        'entity_display': "NOT IN ('movie', 'series', 'game')",
        'title_display': "IN ('movie', 'series')",
        'game_display': "= 'game'",
        'related_card': "NOT IN ('person', 'organization', 'character')",
    }
    return f"""
        IF NEW.kind {kinds[scope]} AND {row('OLD')} IS DISTINCT FROM {row('NEW')} THEN
            PERFORM read_model_bump_source('{scope}', NEW.id, false);
        END IF;
    """


def _convert(reverse=False):
    # Rewrite both the publication fence and reverse index. Never clear a
    # pre-existing stale/deleted flag or materialize revisions for the catalogue.
    scope = f"CASE WHEN d.scope IN ({_SCOPES}) THEN 'entity' ELSE d.scope END" if reverse else """
        CASE
          WHEN d.scope <> 'entity' OR e.id IS NULL THEN d.scope
          WHEN doc.namespace IN ('screen_contributor', 'screen_studio') THEN d.scope
          WHEN doc.namespace IN ('screen_related','game_related') THEN 'related_card'
          WHEN doc.namespace = 'game_detail' AND doc.identity = e.id::text THEN 'game_display'
          WHEN e.kind IN ('person','organization','character') THEN 'entity_display'
          WHEN doc.namespace = 'game_detail' AND e.kind IN ('game','movie','series','book','game_collection','book_series')
            THEN 'related_card'
          WHEN e.kind IN ('movie','series') THEN 'title_display'
          ELSE d.scope
        END"""
    op.execute(f"""
        WITH converted AS (
            SELECT doc.namespace, doc.identity, doc.variant, doc.schema_version,
                   d.source_id, d.scope AS original, d.revision, {scope} AS scope
            FROM read_model_documents doc
            CROSS JOIN LATERAL jsonb_to_recordset(doc.dependencies) d(scope text, source_id bigint, revision bigint)
            LEFT JOIN catalogue_entities e ON d.scope = 'entity' AND e.id = d.source_id
            WHERE doc.namespace IN ('movie_detail','series_detail','game_detail','screen_share_card',
                                    'screen_related','game_related','screen_contributor','screen_studio')
        ), updated AS (
            SELECT c.namespace, c.identity, c.variant, c.schema_version,
                   jsonb_agg(jsonb_build_object('scope', c.scope, 'source_id', c.source_id,
                       'revision', CASE WHEN c.scope = c.original THEN c.revision ELSE coalesce(r.revision,0) END)
                       ORDER BY c.scope, c.source_id) AS dependencies
            FROM converted c LEFT JOIN read_model_source_revisions r
              ON c.original <> c.scope AND r.scope = c.scope AND r.source_id = c.source_id
            GROUP BY c.namespace, c.identity, c.variant, c.schema_version
            HAVING bool_or(c.scope <> c.original)
        )
        UPDATE read_model_documents doc SET dependencies = u.dependencies
        FROM updated u WHERE (doc.namespace,doc.identity,doc.variant,doc.schema_version)
                           = (u.namespace,u.identity,u.variant,u.schema_version)
    """)
    op.execute(f"""
        DELETE FROM read_model_document_dependencies
        WHERE scope IN ('entity', {_SCOPES})
    """)
    op.execute(f"""
        INSERT INTO read_model_document_dependencies
        SELECT DISTINCT d.scope, d.source_id, doc.namespace, doc.identity, doc.variant, doc.schema_version
        FROM read_model_documents doc
        CROSS JOIN LATERAL jsonb_to_recordset(doc.dependencies) d(scope text, source_id bigint)
        WHERE d.scope IN ('entity', {_SCOPES})
    """)


def upgrade():
    changes = ''.join(_projection_change(scope, *spec) for scope, spec in _PROJECTIONS.items())
    op.execute(f"""
        CREATE FUNCTION read_model_project_entity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.id = NEW.id AND OLD.kind = NEW.kind THEN
                {changes}
                RETURN NULL;
            END IF;
            -- Only existing projections can reference a removed entity.
            -- Leave new identities at revision zero until their first change.
            IF TG_OP <> 'INSERT' THEN
                UPDATE read_model_source_revisions SET revision = revision + 1,
                    deleted = TG_OP = 'DELETE' OR OLD.id IS DISTINCT FROM NEW.id
                WHERE source_id = OLD.id AND scope IN ({_SCOPES});
            END IF;
            IF TG_OP <> 'DELETE' THEN
                UPDATE read_model_source_revisions SET revision = revision + 1, deleted = false
                WHERE source_id = NEW.id AND scope IN ({_SCOPES}) AND deleted;
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER read_model_project_entity AFTER INSERT OR DELETE OR UPDATE OF
            id, kind, name, image_url, description, attributes, field_sources,
            canonical_person_id, canonical_company_id ON catalogue_entities
        FOR EACH ROW EXECUTE FUNCTION read_model_project_entity()
    """)
    op.execute('LOCK TABLE read_model_documents IN SHARE ROW EXCLUSIVE MODE')
    _convert()
    op.execute(f"""
        INSERT INTO read_model_source_revisions (scope, source_id)
        SELECT DISTINCT scope, source_id FROM read_model_document_dependencies
        WHERE scope IN ({_SCOPES}) ON CONFLICT DO NOTHING
    """)


def downgrade():
    op.execute('DROP TRIGGER read_model_project_entity ON catalogue_entities')
    op.execute('DROP FUNCTION read_model_project_entity()')
    op.execute('LOCK TABLE read_model_documents IN SHARE ROW EXCLUSIVE MODE')
    _convert(reverse=True)
    op.execute(f"DELETE FROM read_model_source_revisions WHERE scope IN ({_SCOPES})")

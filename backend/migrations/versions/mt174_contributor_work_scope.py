"""Narrow screen_contributor and screen_studio work dependencies to consumed fields."""

from alembic import op

revision = 'mt174_contributor_work_scope'
down_revision = 'mt173_game_credit_lookup'
branch_labels = depends_on = None

_POLICY = ('adult', 'genre_ids', 'genres', 'origin_country', 'original_language', 'production_countries', 'runtime')
_GAME = ('game_class', 'mobile_only', 'platforms', 'game_type', 'ports', 'themes')
_CONTRIBUTOR_WORK = (*_POLICY, 'backdrop_path', 'first_air_date', 'release_date')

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
    'contributor_work_display': (('name', 'image_url'), _CONTRIBUTOR_WORK),
}
_SCOPES = ', '.join(f"'{scope}'" for scope in _PROJECTIONS)
_PREV_SCOPES = ', '.join(f"'{scope}'" for scope in _PROJECTIONS if scope != 'contributor_work_display')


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
        'contributor_work_display': "IN ('movie', 'series')",
    }
    return f"""
        IF NEW.kind {kinds[scope]} AND {row('OLD')} IS DISTINCT FROM {row('NEW')} THEN
            PERFORM read_model_bump_source('{scope}', NEW.id, false);
        END IF;
    """


def _install_function(include_contributor_scope=True):
    specs = _PROJECTIONS if include_contributor_scope else {
        k: v for k, v in _PROJECTIONS.items() if k != 'contributor_work_display'
    }
    scopes_sql = _SCOPES if include_contributor_scope else _PREV_SCOPES
    changes = ''.join(_projection_change(scope, *spec) for scope, spec in specs.items())
    op.execute(f"""
        CREATE OR REPLACE FUNCTION read_model_project_entity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.id = NEW.id AND OLD.kind = NEW.kind THEN
                {changes}
                RETURN NULL;
            END IF;
            IF TG_OP <> 'INSERT' THEN
                UPDATE read_model_source_revisions SET revision = revision + 1,
                    deleted = TG_OP = 'DELETE' OR OLD.id IS DISTINCT FROM NEW.id
                WHERE source_id = OLD.id AND scope IN ({scopes_sql});
            END IF;
            IF TG_OP <> 'DELETE' THEN
                UPDATE read_model_source_revisions SET revision = revision + 1, deleted = false
                WHERE source_id = NEW.id AND scope IN ({scopes_sql}) AND deleted;
            END IF;
            RETURN NULL;
        END;
        $$
    """)


def _convert(reverse=False):
    if reverse:
        scope_expr = """
            CASE
              WHEN d.scope IN ('contributor_work_display', 'entity_display') THEN 'entity'
              ELSE d.scope
            END"""
    else:
        scope_expr = """
            CASE
              WHEN d.scope <> 'entity' OR e.id IS NULL THEN d.scope
              WHEN e.kind IN ('movie', 'series') THEN 'contributor_work_display'
              WHEN e.kind IN ('person', 'organization', 'character') THEN 'entity_display'
              ELSE d.scope
            END"""
    op.execute(f"""
        WITH converted AS (
            SELECT doc.namespace, doc.identity, doc.variant, doc.schema_version,
                   d.source_id, d.scope AS original, d.revision, {scope_expr} AS scope
            FROM read_model_documents doc
            CROSS JOIN LATERAL jsonb_to_recordset(doc.dependencies) d(scope text, source_id bigint, revision bigint)
            LEFT JOIN catalogue_entities e ON d.scope = 'entity' AND e.id = d.source_id
            WHERE doc.namespace IN ('screen_contributor', 'screen_studio')
        ), updated AS (
            SELECT c.namespace, c.identity, c.variant, c.schema_version,
                   jsonb_agg(jsonb_build_object('scope', c.scope, 'source_id', c.source_id,
                       'revision', CASE WHEN c.scope = c.original THEN c.revision ELSE coalesce(r.revision, 0) END)
                       ORDER BY c.scope, c.source_id) AS dependencies
            FROM converted c LEFT JOIN read_model_source_revisions r
              ON c.original <> c.scope AND r.scope = c.scope AND r.source_id = c.source_id
            GROUP BY c.namespace, c.identity, c.variant, c.schema_version
            HAVING bool_or(c.scope <> c.original)
        )
        UPDATE read_model_documents doc SET dependencies = u.dependencies
        FROM updated u WHERE (doc.namespace, doc.identity, doc.variant, doc.schema_version)
                           = (u.namespace, u.identity, u.variant, u.schema_version)
    """)
    op.execute("""
        DELETE FROM read_model_document_dependencies
        WHERE namespace IN ('screen_contributor', 'screen_studio')
          AND scope IN ('entity', 'entity_display', 'contributor_work_display')
    """)
    op.execute("""
        INSERT INTO read_model_document_dependencies
        SELECT DISTINCT d.scope, d.source_id, doc.namespace, doc.identity, doc.variant, doc.schema_version
        FROM read_model_documents doc
        CROSS JOIN LATERAL jsonb_to_recordset(doc.dependencies) d(scope text, source_id bigint)
        WHERE doc.namespace IN ('screen_contributor', 'screen_studio')
          AND d.scope IN ('entity', 'entity_display', 'contributor_work_display')
        ON CONFLICT DO NOTHING
    """)


def upgrade():
    _install_function(include_contributor_scope=True)
    op.execute('LOCK TABLE read_model_documents IN SHARE ROW EXCLUSIVE MODE')
    _convert(reverse=False)
    op.execute("""
        INSERT INTO read_model_source_revisions (scope, source_id)
        SELECT DISTINCT scope, source_id FROM read_model_document_dependencies
        WHERE scope IN ('contributor_work_display', 'entity_display')
        ON CONFLICT DO NOTHING
    """)


def downgrade():
    _install_function(include_contributor_scope=False)
    op.execute('LOCK TABLE read_model_documents IN SHARE ROW EXCLUSIVE MODE')
    _convert(reverse=True)
    op.execute("DELETE FROM read_model_source_revisions WHERE scope = 'contributor_work_display'")

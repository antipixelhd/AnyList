"""Include every vote field read through a native screen relationship binding."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _SOURCES, _changes


revision = 'mt115_related_vote_sources'
down_revision = 'mt114_related_detail_sources'
branch_labels = depends_on = None


def _update_media_capture(*vote_fields):
    columns, where, sources = _SOURCES['media']
    if vote_fields:
        columns += ', ' + ', '.join(vote_fields)
    changes = _changes(columns, where, 'UPDATE')
    op.execute(f"""
        CREATE OR REPLACE FUNCTION related_detail_sources_3_update() RETURNS trigger LANGUAGE plpgsql AS $$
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


def upgrade():
    _update_media_capture("tmdb_data -> 'imdb_votes'", "tmdb_data -> 'imdb' -> 'votes'")


def downgrade():
    _update_media_capture()
    op.execute("""DELETE FROM read_model_documents
        WHERE namespace IN ('screen_related', 'game_related') AND schema_version = 2""")

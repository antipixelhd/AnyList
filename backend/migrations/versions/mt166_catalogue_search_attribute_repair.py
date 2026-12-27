"""Normalize malformed screen catalogue attributes before indexed search reads them."""

from alembic import op


revision = "mt166_catalogue_search_attribute_repair"
down_revision = "mt165_search_ram_completion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Provider payloads are untrusted. Keep only the typed shapes consumed by
    # search and remove malformed values. The catalogue-title trigger rebuilds
    # affected compact rows in the same transaction, so this is a one-time
    # repair rather than a slower per-search compatibility branch.
    op.execute(r"""
        WITH repaired AS (
            SELECT e.id,
                   jsonb_strip_nulls(e.attributes || jsonb_build_object(
                       'popularity', CASE WHEN jsonb_typeof(e.attributes->'popularity') = 'number'
                                          THEN e.attributes->'popularity' END,
                       'vote_count', CASE WHEN jsonb_typeof(e.attributes->'vote_count') = 'number'
                                          THEN e.attributes->'vote_count' END,
                       'vote_average', CASE WHEN jsonb_typeof(e.attributes->'vote_average') = 'number'
                                            THEN e.attributes->'vote_average' END,
                       'runtime', CASE WHEN jsonb_typeof(e.attributes->'runtime') = 'number'
                                       THEN e.attributes->'runtime' END,
                       'episode_count', CASE WHEN jsonb_typeof(e.attributes->'episode_count') = 'number'
                                             THEN e.attributes->'episode_count' END,
                       'genres', CASE WHEN jsonb_typeof(e.attributes->'genres') = 'array'
                                     THEN e.attributes->'genres' END,
                       'genre_ids', CASE WHEN jsonb_typeof(e.attributes->'genre_ids') = 'array'
                                        THEN e.attributes->'genre_ids' END,
                       'aliases', CASE WHEN jsonb_typeof(e.attributes->'aliases') = 'array'
                                      THEN e.attributes->'aliases' END,
                       'origin_country', CASE WHEN jsonb_typeof(e.attributes->'origin_country') = 'array'
                                             THEN e.attributes->'origin_country' END,
                       'origin_countries', CASE WHEN jsonb_typeof(e.attributes->'origin_countries') = 'array'
                                               THEN e.attributes->'origin_countries' END,
                       'production_countries', CASE WHEN jsonb_typeof(e.attributes->'production_countries') = 'array'
                                                   THEN e.attributes->'production_countries' END,
                       'release_date', CASE WHEN jsonb_typeof(e.attributes->'release_date') = 'string'
                                           THEN e.attributes->'release_date' END,
                       'first_air_date', CASE WHEN jsonb_typeof(e.attributes->'first_air_date') = 'string'
                                             THEN e.attributes->'first_air_date' END
                   )) AS attributes
            FROM catalogue_entities e
            WHERE e.kind IN ('movie', 'series')
              AND (
                jsonb_typeof(e.attributes->'popularity') NOT IN ('null', 'number') OR
                jsonb_typeof(e.attributes->'vote_count') NOT IN ('null', 'number') OR
                jsonb_typeof(e.attributes->'vote_average') NOT IN ('null', 'number') OR
                jsonb_typeof(e.attributes->'runtime') NOT IN ('null', 'number') OR
                jsonb_typeof(e.attributes->'episode_count') NOT IN ('null', 'number') OR
                jsonb_typeof(e.attributes->'genres') NOT IN ('null', 'array') OR
                jsonb_typeof(e.attributes->'genre_ids') NOT IN ('null', 'array') OR
                jsonb_typeof(e.attributes->'aliases') NOT IN ('null', 'array') OR
                jsonb_typeof(e.attributes->'origin_country') NOT IN ('null', 'array') OR
                jsonb_typeof(e.attributes->'origin_countries') NOT IN ('null', 'array') OR
                jsonb_typeof(e.attributes->'production_countries') NOT IN ('null', 'array') OR
                jsonb_typeof(e.attributes->'release_date') NOT IN ('null', 'string') OR
                jsonb_typeof(e.attributes->'first_air_date') NOT IN ('null', 'string')
              )
        )
        UPDATE catalogue_entities e
        SET attributes = repaired.attributes
        FROM repaired
        WHERE e.id = repaired.id
    """)
    op.execute("ANALYZE catalogue_entities")


def downgrade() -> None:
    # Original malformed payloads cannot be reconstructed safely.
    pass

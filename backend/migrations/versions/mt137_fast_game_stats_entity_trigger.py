"""Avoid full-table scans on catalogue_entities in game_stats_entity_metadata_changed."""

from alembic import op

revision = 'mt137_fast_game_stats_entity_trigger'
down_revision = 'mt136_person_imdb_id_index'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE OR REPLACE FUNCTION game_stats_entity_metadata_changed() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE works integer[];
      BEGIN
        IF NOT EXISTS (
          SELECT 1 FROM new_rows n JOIN old_rows o USING(id)
          WHERE n.kind IN ('game', 'person', 'organization')
            AND (n.name,n.image_url,n.canonical_person_id,n.canonical_company_id,n.attributes->'game_class',
                 n.attributes->'adult',n.attributes->'genres',n.attributes->'genre_filters',n.attributes->'release_date',
                 n.attributes->'completion_estimates',n.attributes->'achievement_catalogue'->'total',
                 n.attributes->'steam_progress_apps',n.attributes->'steam_progress_totals') IS DISTINCT FROM
                (o.name,o.image_url,o.canonical_person_id,o.canonical_company_id,o.attributes->'game_class',
                 o.attributes->'adult',o.attributes->'genres',o.attributes->'genre_filters',o.attributes->'release_date',
                 o.attributes->'completion_estimates',o.attributes->'achievement_catalogue'->'total',
                 o.attributes->'steam_progress_apps',o.attributes->'steam_progress_totals')
        ) THEN
          RETURN NULL;
        END IF;
        WITH changed AS MATERIALIZED (
          SELECT n.id, n.kind FROM new_rows n JOIN old_rows o USING(id)
          WHERE n.kind IN ('game', 'person', 'organization')
            AND (n.name,n.image_url,n.canonical_person_id,n.canonical_company_id,n.attributes->'game_class',
                 n.attributes->'adult',n.attributes->'genres',n.attributes->'genre_filters',n.attributes->'release_date',
                 n.attributes->'completion_estimates',n.attributes->'achievement_catalogue'->'total',
                 n.attributes->'steam_progress_apps',n.attributes->'steam_progress_totals') IS DISTINCT FROM
                (o.name,o.image_url,o.canonical_person_id,o.canonical_company_id,o.attributes->'game_class',
                 o.attributes->'adult',o.attributes->'genres',o.attributes->'genre_filters',o.attributes->'release_date',
                 o.attributes->'completion_estimates',o.attributes->'achievement_catalogue'->'total',
                 o.attributes->'steam_progress_apps',o.attributes->'steam_progress_totals')
        ),
        changed_contrib AS MATERIALIZED (
          SELECT id FROM changed WHERE kind IN ('person', 'organization')
        ),
        contrib_ids AS MATERIALIZED (
          SELECT id FROM changed_contrib
          UNION
          SELECT p.id FROM catalogue_entities p JOIN changed_contrib c ON p.canonical_person_id = c.id
          UNION
          SELECT p.id FROM catalogue_entities p JOIN changed_contrib c ON p.canonical_company_id = c.id
        ),
        affected AS (
          SELECT id FROM changed WHERE kind = 'game'
          UNION
          SELECT c.work_id FROM catalogue_credits c JOIN contrib_ids ci ON c.contributor_id = ci.id
        )
        SELECT array_agg(id) INTO works FROM affected;
        IF works IS NOT NULL THEN
          PERFORM game_stats_mark_metadata(works);
        END IF;
        RETURN NULL;
      END $$""")


def downgrade():
    op.execute("""CREATE OR REPLACE FUNCTION game_stats_entity_metadata_changed() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE works integer[];
      BEGIN
        WITH changed AS(SELECT n.id,n.kind FROM new_rows n JOIN old_rows o USING(id) WHERE
          (n.name,n.image_url,n.canonical_person_id,n.canonical_company_id,n.attributes->'game_class',
           n.attributes->'adult',n.attributes->'genres',n.attributes->'genre_filters',n.attributes->'release_date',
           n.attributes->'completion_estimates',n.attributes->'achievement_catalogue'->'total',n.attributes->'steam_progress_apps',n.attributes->'steam_progress_totals') IS DISTINCT FROM
          (o.name,o.image_url,o.canonical_person_id,o.canonical_company_id,o.attributes->'game_class',
           o.attributes->'adult',o.attributes->'genres',o.attributes->'genre_filters',o.attributes->'release_date',
           o.attributes->'completion_estimates',o.attributes->'achievement_catalogue'->'total',o.attributes->'steam_progress_apps',o.attributes->'steam_progress_totals')),
        affected AS(SELECT id FROM changed WHERE kind='game' UNION
          SELECT c.work_id FROM catalogue_credits c WHERE c.contributor_id IN(
            SELECT id FROM changed UNION SELECT p.id FROM catalogue_entities p WHERE
              p.canonical_person_id IN(SELECT id FROM changed) OR p.canonical_company_id IN(SELECT id FROM changed)))
        SELECT array_agg(id) INTO works FROM affected;
        PERFORM game_stats_mark_metadata(works); RETURN NULL;
      END $$""")

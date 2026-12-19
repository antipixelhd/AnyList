"""Project public contributor search operands independently of viewer settings."""
from alembic import op
from migrations.versions.mt050_contributor_search import JOBS

revision = 'mt141_contributor_discovery'
down_revision = 'mt140_short_title_search'
branch_labels = depends_on = None


def upgrade():
    # Keep credit and work inputs separate. Concurrent updates cannot overwrite
    # each other's facts, and a title correction is one write regardless of cast.
    op.execute("""CREATE TABLE contributor_search_work (
        work_id integer PRIMARY KEY REFERENCES catalogue_entities(id) ON DELETE CASCADE,
        movie boolean NOT NULL, runtime real, categories integer[] NOT NULL,
        anime boolean NOT NULL, popularity real NOT NULL, votes integer NOT NULL,
        released text
    )""")
    op.execute("""CREATE TABLE contributor_search_credit (
        credit_id integer PRIMARY KEY REFERENCES catalogue_credits(id) ON DELETE CASCADE,
        contributor_id integer NOT NULL, work_id integer NOT NULL,
        section text NOT NULL, person_popularity real, series_only boolean NOT NULL,
        studio_only boolean NOT NULL
    )""")
    op.execute("""CREATE INDEX ix_contributor_witness ON contributor_search_credit
        (contributor_id, section, work_id) INCLUDE (person_popularity, series_only, studio_only, credit_id)""")
    op.execute("""CREATE INDEX ix_contributor_short_name ON catalogue_contributor_search
        (kind, lower(name) text_pattern_ops) WHERE work_count > 0 OR game_work_count > 0""")
    op.execute("""CREATE VIEW searchable_work_facts AS
        SELECT w.id AS work_id, w.kind='movie' AS movie,
            CASE WHEN a->>'runtime' ~ '^[0-9]{1,6}([.][0-9]+)?$' THEN nullif((a->>'runtime')::real,0) END AS runtime,
            g.ids AS categories,
            coalesce(16=ANY(g.ids) AND (a->>'original_language'='ja'
                OR upper(concat_ws(' ',a->>'origin_country',a->>'origin_countries',
                    a->>'production_countries',a->>'countries')) LIKE '%"JP"%'),false) AS anime,
            CASE WHEN a->>'popularity' ~ '^[0-9]{1,12}([.][0-9]+)?$' THEN (a->>'popularity')::real ELSE 0 END AS popularity,
            CASE WHEN a->>'vote_count' ~ '^[0-9]{1,9}$' THEN (a->>'vote_count')::int ELSE 0 END AS votes,
            coalesce(nullif(a->>'release_date',''),a->>'first_air_date') AS released
        FROM catalogue_entities w
        CROSS JOIN LATERAL (SELECT w.attributes AS a) attrs
        CROSS JOIN LATERAL (
          SELECT ARRAY(SELECT DISTINCT tag FROM (
            SELECT CASE
              WHEN item->>'slug'='awards-show' THEN -36
              WHEN lower(coalesce(item->>'name',item#>>'{}')) IN ('awards show','awards-show') THEN -36
              WHEN lower(coalesce(item->>'name',item#>>'{}'))='animation' THEN 16
              WHEN lower(coalesce(item->>'name',item#>>'{}'))='documentary' THEN 99
              WHEN lower(coalesce(item->>'name',item#>>'{}'))='music' THEN 10402
              WHEN lower(coalesce(item->>'name',item#>>'{}'))='tv movie' THEN 10770
              WHEN lower(coalesce(item->>'name',item#>>'{}'))='news' THEN 10763
              WHEN lower(coalesce(item->>'name',item#>>'{}'))='reality' THEN 10764
              WHEN lower(coalesce(item->>'name',item#>>'{}')) IN ('soap','soap opera') THEN 10766
              WHEN lower(coalesce(item->>'name',item#>>'{}')) IN ('talk','talk show') THEN 10767
              WHEN coalesce(item->>'id',item#>>'{}') ~ '^-?[0-9]{1,8}$'
                THEN coalesce(item->>'id',item#>>'{}')::int
            END tag
            FROM jsonb_array_elements(
              (CASE WHEN jsonb_typeof(a->'genres')='array' THEN a->'genres' ELSE '[]' END) ||
              (CASE WHEN jsonb_typeof(a->'genre_ids')='array' THEN a->'genre_ids' ELSE '[]' END)
            ) item
          ) tags WHERE tag IS NOT NULL ORDER BY tag) AS ids
        ) g
        WHERE w.kind IN ('movie','series') AND a->>'adult' IS DISTINCT FROM 'true'
            AND a->>'source_active' IS DISTINCT FROM 'false'
    """)
    # Keep principal selection independent of the title table. For pre-policy
    # credits the series cast limit is 24, compared with 16 for a movie.
    op.execute(fr"""CREATE VIEW searchable_credit_facts AS
        SELECT c.id credit_id, c.contributor_id, c.work_id,
            CASE WHEN c.role='actor' THEN 'actor'
                 WHEN c.role='producer' THEN 'producer'
                 ELSE 'staff' END section,
            CASE WHEN c.provider='tmdb' AND c.attributes->>'popularity' ~ '^[0-9]{{1,12}}([.][0-9]+)?$'
                THEN (c.attributes->>'popularity')::real END person_popularity,
            coalesce(c.attributes->>'principal' IS NULL AND
                ((c.role='actor' AND c.position>=16) OR lower(c.role_label)='executive producer'),false) series_only,
            coalesce(c.attributes->>'principal'='false',false)
                OR (c.role='producer' AND lower(coalesce(c.role_label,c.role)) NOT IN ({JOBS})) studio_only
        FROM catalogue_credits c
        WHERE c.attributes->>'source_active' IS DISTINCT FROM 'false'
          AND coalesce(c.character_label,'') !~* '\y(uncredited|archive footage|archive sound)\y'
          AND (c.role='producer' OR (
            c.attributes->>'principal' IS DISTINCT FROM 'false'
            AND ((c.role='actor' AND (c.attributes->>'principal'='true' OR c.position IS NULL OR c.position<24))
            OR lower(coalesce(c.role_label,replace(c.role,'_',' '))) IN ({JOBS}))))
    """)
    for source, label in (('catalogue_entities', 'work'), ('catalogue_credits', 'credit')):
        key = label + '_id'
        target = 'contributor_search_' + label
        view = 'searchable_' + label + '_facts'
        for action in ('insert', 'update'):
            name = f'project_search_{label}_{action}'
            # Compare only inputs that can affect this projection.
            fields = (["kind"] + ["attributes->'" + field + "'" for field in (
                'adult', 'source_active', 'genres', 'genre_ids', 'original_language', 'origin_country',
                'origin_countries', 'production_countries', 'countries', 'runtime', 'vote_count',
                'popularity', 'release_date', 'first_air_date')] if label == 'work' else [
                'work_id','contributor_id','role','role_label','character_label','position','provider',
                "attributes->'principal'", "attributes->'source_active'", "attributes->'popularity'"])
            changes = 'SELECT n.id FROM new_rows n'
            refs = 'NEW TABLE AS new_rows'
            if action == 'update':
                refs += ' OLD TABLE AS old_rows'
                changes += ' JOIN old_rows o USING(id) WHERE '
                if label == 'work':
                    changes += "(n.kind IN ('movie','series') OR o.kind IN ('movie','series')) AND "
                changes += ('(' + ','.join('n.'+f for f in fields) + ') IS DISTINCT FROM ('
                            + ','.join('o.'+f for f in fields) + ')')
            elif label == 'work':
                changes += " WHERE n.kind IN ('movie','series')"
            op.execute(f"""CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE ids integer[];
            BEGIN
                SELECT array_agg(id) INTO ids FROM ({changes}) changes;
                IF ids IS NULL THEN RETURN NULL; END IF;
                DELETE FROM {target} WHERE {key}=ANY(ids);
                INSERT INTO {target} SELECT * FROM {view} WHERE {key}=ANY(ids);
                RETURN NULL;
            END $$""")
            op.execute(f"""CREATE TRIGGER {name} AFTER {action} ON {source}
                REFERENCING {refs} FOR EACH STATEMENT EXECUTE FUNCTION {name}()""")
    # Backfill existing mirrors with the resumable CLI before flag activation.
    # No long credit scan under the deployment's DDL locks.


def downgrade():
    for source, label in (('catalogue_credits', 'credit'), ('catalogue_entities', 'work')):
        for action in ('insert', 'update'):
            name = f'project_search_{label}_{action}'
            op.execute(f'DROP TRIGGER {name} ON {source}')
            op.execute(f'DROP FUNCTION {name}()')
        op.execute(f'DROP VIEW searchable_{label}_facts')
        op.execute(f'DROP TABLE contributor_search_{label}')
    op.execute('DROP INDEX ix_contributor_short_name')

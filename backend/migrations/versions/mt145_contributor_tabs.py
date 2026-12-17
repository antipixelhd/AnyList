"""Maintain compact career domain flags independently of search principal thresholds."""
from alembic import op
from migrations.versions.mt061_game_contributor_search import edit_function

revision = 'mt145_contributor_tabs'
down_revision = 'mt144_quick_title_prefixes'
branch_labels = depends_on = None

OLD = "'actor','voice_actor','narrator'"
NEW = OLD + ",'archive_sound','archive_footage'"


def game_roles(old, new):
    edit_function('refresh_game_contributor_search(integer[])', [(old, new, 2)])
    op.execute("""SELECT refresh_game_contributor_search(ARRAY(
        SELECT entity_id FROM catalogue_contributor_search WHERE game_work_count>0
        AND (game_roles @> '[["archive_sound"]]' OR game_roles @> '[["archive_footage"]]')))""")


def upgrade():
    game_roles(OLD, NEW)
    op.execute("""CREATE TABLE contributor_tab_index (
        entity_id integer PRIMARY KEY REFERENCES catalogue_contributor_search(entity_id) ON DELETE CASCADE,
        movie boolean NOT NULL, series boolean NOT NULL,
        staff_movie boolean NOT NULL, staff_series boolean NOT NULL
    )""")
    # Keep a row for empty careers too. A concurrent refresh always wins
    # against the initial INSERT ... ON CONFLICT DO NOTHING backfill.
    op.execute(r"""CREATE VIEW contributor_tab_facts AS
        SELECT s.entity_id,
          coalesce(bool_or(w.kind='movie' AND (s.kind='organization' OR a.acting)),false) movie,
          coalesce(bool_or(w.kind='series' AND (s.kind='organization' OR a.acting)),false) series,
          coalesce(bool_or(w.kind='movie' AND s.kind='person' AND NOT a.acting),false) staff_movie,
          coalesce(bool_or(w.kind='series' AND s.kind='person' AND NOT a.acting),false) staff_series
        FROM catalogue_contributor_search s
        JOIN catalogue_entities p ON coalesce(p.canonical_person_id,p.canonical_company_id,p.id)=s.entity_id
        LEFT JOIN catalogue_credits c ON c.contributor_id=p.id
        CROSS JOIN LATERAL (SELECT lower(coalesce(nullif(c.role_label,''),replace(c.role,'_',' '))) label) l
        CROSS JOIN LATERAL (SELECT c.role='actor' OR label IN
          ('actor','acting','voice actor','voice acting','guest star','gueststar','self') acting) a
        LEFT JOIN catalogue_entities w ON w.id=c.work_id AND w.kind IN ('movie','series')
          AND w.attributes->>'adult' IS DISTINCT FROM 'true'
          AND ((s.kind='organization' AND c.role='producer') OR
            (s.kind='person' AND regexp_replace(trim(label),'[_\s-]+',' ','g') NOT IN
              ('','contributor','unknown','acknowledgement','acknowledgements','acknowledgment','acknowledgments',
               'dedication','dedicatee','in memory of','in loving memory of','inspiration','original concept')
            AND replace(label,'_',' ') !~ '\y(thanks?|ideas?|uncredited|archive footage|archive sound)\y'
            AND (NOT a.acting OR coalesce(c.character_label,'') !~* '\y(uncredited|archive footage|archive sound)\y')))
        GROUP BY s.entity_id""")
    # Run after deployment with one transaction per batch, outside DDL locks.
    op.execute("""CREATE FUNCTION backfill_contributor_tabs(after_id integer, batch_size integer)
      RETURNS integer LANGUAGE sql AS $$
        WITH batch AS MATERIALIZED (
          SELECT entity_id FROM catalogue_contributor_search WHERE entity_id>after_id
          ORDER BY entity_id LIMIT batch_size FOR KEY SHARE
        ), inserted AS (
          INSERT INTO contributor_tab_index SELECT * FROM contributor_tab_facts
          WHERE entity_id=ANY(ARRAY(SELECT entity_id FROM batch))
          ON CONFLICT DO NOTHING
        )
        SELECT max(entity_id) FROM batch
      $$""")
    op.execute("""CREATE FUNCTION refresh_contributor_tabs() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE ids integer[];
      BEGIN
        IF TG_TABLE_NAME='catalogue_entities' THEN
          SELECT array_agg(DISTINCT coalesce(p.canonical_person_id,p.canonical_company_id,p.id)) INTO ids
          FROM catalogue_credits c JOIN catalogue_entities p ON p.id=c.contributor_id
          WHERE c.work_id=NEW.id;
        ELSE
          SELECT array_agg(entity_id) INTO ids FROM changed;
        END IF;
        IF ids IS NULL THEN RETURN NULL; END IF;
        INSERT INTO contributor_tab_index SELECT * FROM contributor_tab_facts
          WHERE entity_id=ANY(ids)
        ON CONFLICT(entity_id) DO UPDATE SET movie=excluded.movie,series=excluded.series,
          staff_movie=excluded.staff_movie,staff_series=excluded.staff_series
        WHERE contributor_tab_index IS DISTINCT FROM excluded;
        RETURN NULL;
      END $$""")
    op.execute("""CREATE TRIGGER refresh_tab_visibility AFTER UPDATE OF attributes ON catalogue_entities
        FOR EACH ROW WHEN (NEW.kind IN ('movie','series') AND
            OLD.attributes->>'adult' IS DISTINCT FROM NEW.attributes->>'adult')
        EXECUTE FUNCTION refresh_contributor_tabs()""")
    for action in ('insert','update'):
        op.execute(f"""CREATE TRIGGER refresh_tabs_{action} AFTER {action} ON catalogue_contributor_search
            REFERENCING NEW TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION refresh_contributor_tabs()""")


def downgrade():
    op.execute('DROP TRIGGER refresh_tab_visibility ON catalogue_entities')
    for action in ('insert','update'):
        op.execute(f'DROP TRIGGER refresh_tabs_{action} ON catalogue_contributor_search')
    op.execute('DROP FUNCTION refresh_contributor_tabs()')
    op.execute('DROP FUNCTION backfill_contributor_tabs(integer,integer)')
    op.execute('DROP VIEW contributor_tab_facts')
    op.execute('DROP TABLE contributor_tab_index')
    game_roles(NEW, OLD)

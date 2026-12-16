"""Indexed name completions and transactionally invalidated public search ranks."""
from alembic import op

revision = 'mt142_contributor_ranks'
down_revision = 'mt141_contributor_discovery'
branch_labels = depends_on = None

# Only public facts. No viewer cache or per-account settings.
def upgrade():
    op.execute("""CREATE TABLE contributor_rank (
        entity_id integer PRIMARY KEY REFERENCES catalogue_contributor_search(entity_id) ON DELETE CASCADE,
        facts jsonb NOT NULL, valid_until text
    )""")
    op.execute("""CREATE TABLE contributor_rank_dirty (
        entity_id integer PRIMARY KEY, changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )""")
    op.execute("CREATE INDEX ix_contributor_dirty_time ON contributor_rank_dirty(changed_at,entity_id)")
    for size in (2, 3):
        for count in ('work_count', 'game_work_count'):
            op.execute(f"""CREATE INDEX ix_name_{size}_{count} ON catalogue_contributor_search
                (kind,left(lower(name),{size}),{count} DESC,entity_id) WHERE {count}>0""")
    op.execute("""CREATE FUNCTION dirty_contributor_ranks(ids int[]) RETURNS void LANGUAGE sql AS $$
        INSERT INTO contributor_rank_dirty(entity_id)
        SELECT DISTINCT id FROM unnest(ids) id WHERE id IS NOT NULL ORDER BY id
        ON CONFLICT(entity_id) DO UPDATE SET changed_at=excluded.changed_at
    $$""")
    op.execute("""CREATE FUNCTION dirty_contributor_work(ids int[]) RETURNS void LANGUAGE sql AS $$
        SELECT dirty_contributor_ranks(ARRAY(
            SELECT coalesce(p.canonical_person_id,p.canonical_company_id,p.id)
            FROM catalogue_credits c JOIN catalogue_entities p ON p.id=c.contributor_id
            WHERE c.work_id=ANY(ids)))
    $$""")
    for relation, actions, body in (
        ('catalogue_contributor_search', ('INSERT', 'UPDATE'),
         'PERFORM dirty_contributor_ranks(ARRAY(SELECT entity_id FROM changed WHERE work_count>0));'),
        ('contributor_search_work', ('INSERT','DELETE'),
         'PERFORM dirty_contributor_work(ARRAY(SELECT work_id FROM changed));'),
        ('contributor_search_credit', ('INSERT','DELETE'),
         '''PERFORM dirty_contributor_ranks(ARRAY(
              SELECT coalesce(p.canonical_person_id,p.canonical_company_id,p.id)
              FROM (SELECT DISTINCT contributor_id FROM changed) c
              JOIN catalogue_entities p ON p.id=c.contributor_id));'''),
    ):
        for action in actions:
            name = 'dirty_rank_' + relation + '_' + action.lower()
            ref = 'OLD' if action == 'DELETE' else 'NEW'
            op.execute(f"""CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN IF EXISTS(SELECT FROM changed) THEN {body} END IF; RETURN NULL; END $$""")
            op.execute(f"""CREATE TRIGGER {name} AFTER {action} ON {relation}
                REFERENCING {ref} TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION {name}()""")
    op.execute("""CREATE FUNCTION dirty_legacy_ranks() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_TABLE_NAME='media' THEN
            PERFORM dirty_contributor_work(ARRAY(SELECT entity_id FROM catalogue_legacy_links WHERE media_id=NEW.id));
          ELSE
            PERFORM dirty_contributor_work(ARRAY[NEW.entity_id, OLD.entity_id]);
          END IF;
          RETURN NULL;
        END $$""")
    op.execute("""CREATE TRIGGER dirty_legacy_ranks AFTER UPDATE OF adult ON media FOR EACH ROW
        WHEN (OLD.adult IS DISTINCT FROM NEW.adult) EXECUTE FUNCTION dirty_legacy_ranks()""")
    op.execute("""CREATE TRIGGER dirty_legacy_ranks AFTER INSERT OR UPDATE OR DELETE ON catalogue_legacy_links
        FOR EACH ROW EXECUTE FUNCTION dirty_legacy_ranks()""")


def downgrade():
    for relation in ('media', 'catalogue_legacy_links'):
        op.execute(f'DROP TRIGGER dirty_legacy_ranks ON {relation}')
    op.execute('DROP FUNCTION dirty_legacy_ranks()')
    for relation in ('catalogue_contributor_search', 'contributor_search_credit', 'contributor_search_work'):
        for action in ('insert', 'update' if relation == 'catalogue_contributor_search' else 'delete'):
            name = 'dirty_rank_' + relation + '_' + action
            op.execute(f'DROP TRIGGER {name} ON {relation}')
            op.execute(f'DROP FUNCTION {name}()')
    op.execute('DROP FUNCTION dirty_contributor_work(int[])')
    op.execute('DROP FUNCTION dirty_contributor_ranks(int[])')
    op.execute('DROP TABLE contributor_rank_dirty, contributor_rank')
    for size in (2,3):
        for count in ('work_count','game_work_count'):
            op.execute(f'DROP INDEX ix_name_{size}_{count}')

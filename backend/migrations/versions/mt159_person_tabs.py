"""Invalidate person availability on domain transitions and track active screen credits."""
from alembic import op
from migrations.versions.mt061_game_contributor_search import edit_function

revision = 'mt159_person_tabs'
down_revision = 'mt158_achievement_group_order'
branch_labels = depends_on = None


def _credit_policy(upgrading):
    # Extend the existing statement-level change detector, including reactivations.
    edits = []
    for side in ('before', 'after'):
        old = f'{side}.character_label)'
        new = f"{side}.character_label, {side}.attributes->>'source_active')"
        edits.append((old, new, 2) if upgrading else (new, old, 2))
    edit_function('screen_contributor_credits_update()', edits)

    # A Screen-only edit otherwise rewrites the identical Games summary
    # and makes mt145 aggregate every affected career a second time.
    old = 'WHERE summary.entity_id=root.id AND root.id=ANY(targets);'
    new = old[:-1] + ''' AND
        (summary.game_work_count,summary.game_actor_count,summary.game_staff_count,summary.game_roles)
        IS DISTINCT FROM (coalesce(stats.total,0),coalesce(stats.actors,0),
                          coalesce(stats.staff,0),coalesce(stats.roles,'[]'));'''
    edit_function('refresh_game_contributor_search(integer[])', [
        (old, new, 1) if upgrading else (new, old, 1)])

    # Keep mt145's role and character policy intact. Filter inactive edges in
    # the outer join so an empty career still has a row.
    bind = op.get_bind()
    view = bind.exec_driver_sql("SELECT pg_get_viewdef('contributor_tab_facts'::regclass)").scalar_one()
    old = '(c.contributor_id = p.id)'
    new = f"({old} AND ((c.attributes ->> 'source_active'::text) IS DISTINCT FROM 'false'::text))"
    source, target = (old, new) if upgrading else (new, old)
    if view.count(source) != 1:
        raise RuntimeError('Unexpected contributor tab view')
    bind.exec_driver_sql('CREATE OR REPLACE VIEW contributor_tab_facts AS ' + view.replace(source, target))


def _refresh_trigger(upgrading):
    # The search projection writes Screen and Games in separate statements.
    # A Games-only update cannot change Screen flags. Avoid scanning every
    # member's credits again, even for roles with unchanged availability.
    old = 'SELECT array_agg(entity_id) INTO ids FROM changed;'
    new = f"""IF TG_OP='UPDATE' THEN
            SELECT array_agg(n.entity_id) FILTER (WHERE
                (n.game_actor_count,n.game_staff_count,n.game_work_count,n.game_roles)
                IS NOT DISTINCT FROM (o.game_actor_count,o.game_staff_count,o.game_work_count,o.game_roles)),
                array_agg(n.entity_id::text) FILTER (WHERE n.kind='person' AND
                    ((o.game_actor_count>0) <> (n.game_actor_count>0)
                     OR (o.game_staff_count>0) <> (n.game_staff_count>0)))
            INTO ids, game_changes FROM changed n JOIN previous_tabs o USING (entity_id);
            IF game_changes IS NOT NULL THEN
                DELETE FROM catalogue_metadata_snapshots WHERE provider='anylist'
                  AND kind='person_tab_availability' AND external_id=ANY(game_changes);
            END IF;
          ELSE
            {old}
          END IF;"""
    edits = [('DECLARE ids integer[];', 'DECLARE ids integer[]; game_changes text[];', 1), (old, new, 1)]
    edit_function('refresh_contributor_tabs()', edits if upgrading else [(b,a,n) for a,b,n in edits])
    refs = 'OLD TABLE AS previous_tabs' if upgrading else ''
    op.execute(f"""CREATE OR REPLACE TRIGGER refresh_tabs_update AFTER UPDATE ON catalogue_contributor_search
        REFERENCING {refs} NEW TABLE AS changed FOR EACH STATEMENT EXECUTE FUNCTION refresh_contributor_tabs()""")


def upgrade():
    _credit_policy(True)
    _refresh_trigger(True)
    # mt145 only updates rows whose flags changed. Snapshot deletes also
    # fire read-model triggers, so issue at most one delete per batch.
    op.execute("""
        CREATE FUNCTION invalidate_person_tabs() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT FROM current_tabs) THEN
                DELETE FROM catalogue_metadata_snapshots WHERE provider='anylist'
                  AND kind='person_tab_availability'
                  AND external_id=ANY(ARRAY(SELECT entity_id::text FROM current_tabs));
            END IF;
            RETURN NULL;
        END $$""")
    op.execute("""
        CREATE TRIGGER invalidate_screen_tabs AFTER UPDATE ON contributor_tab_index
        REFERENCING NEW TABLE AS current_tabs
        FOR EACH STATEMENT EXECUTE FUNCTION invalidate_person_tabs()""")


def downgrade():
    op.execute('DROP TRIGGER invalidate_screen_tabs ON contributor_tab_index')
    op.execute('DROP FUNCTION invalidate_person_tabs()')
    _refresh_trigger(False)
    _credit_policy(False)

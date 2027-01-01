"""Bound game reclassification by the work-leading credits index."""
from migrations.versions.mt061_game_contributor_search import edit_function

revision = "mt173_game_credit_lookup"
down_revision = "mt172_mirror_delivery"
branch_labels = None
depends_on = None
online_migration = True

# OR with a subplan forces PostgreSQL to filter the entire credit index.
# Both branches select work IDs. Combine them before the indexed lookup.
CHILDREN = """SELECT source_id FROM catalogue_relationships
          WHERE target_id=ANY(changed) AND relation IN ('port','expansion')"""
OLD = f"c.work_id=ANY(changed) OR c.work_id IN ({CHILDREN})"
NEW = f"c.work_id=ANY(changed || ARRAY({CHILDREN}))"


def upgrade():
    edit_function("contributor_game_work_changed()", [(OLD, NEW, 1)])


def downgrade():
    edit_function("contributor_game_work_changed()", [(NEW, OLD, 1)])

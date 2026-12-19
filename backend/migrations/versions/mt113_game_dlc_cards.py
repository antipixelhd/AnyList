"""Include DLC display fields and sort order in prepared detail invalidation."""

from alembic import op

revision = 'mt113_game_dlc_cards'
down_revision = 'mt112_game_detail_dlc'
branch_labels = None
depends_on = None


def _update(fields):
    before = ', '.join(f'b.{field}' for field in fields)
    after = ', '.join(f'a.{field}' for field in fields)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION game_detail_dlc_child_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM read_model_bump_source('game_detail_dlc', parent.target_id, false)
            FROM (
                SELECT DISTINCT target_id FROM catalogue_relationships
                WHERE relation IN ('dlc', 'expansion') AND attributes ->> 'source_active' IS DISTINCT FROM 'false'
                AND source_id IN (
                    SELECT a.id FROM old_rows b JOIN new_rows a USING (id)
                    WHERE ({before}) IS DISTINCT FROM ({after})
                )
            ) parent ORDER BY parent.target_id;
            RETURN NULL;
        END;
        $$;
    """)


_ELIGIBILITY = ('kind', 'name', "attributes ->> 'game_class'")


def upgrade():
    _update((*_ELIGIBILITY, 'image_url', 'description', "attributes ->> 'release_date'"))


def downgrade():
    _update(_ELIGIBILITY)
    op.execute("DELETE FROM read_model_documents WHERE namespace = 'game_detail' AND schema_version = 3")

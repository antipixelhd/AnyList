"""Default to hiding awards shows while retaining customized selections."""

from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = 'mt133_awards_show_exclusion'
down_revision = 'mt132_screen_contributor_credits'
branch_labels = depends_on = None

PREVIOUS = '[99, 10402, 10763, 10764, 10766, 10767, 10770]'
CURRENT = '[-36, 99, 10402, 10763, 10764, 10766, 10767, 10770]'


def upgrade():
    op.alter_column('user_profiles', 'excluded_categories', existing_type=JSONB(),
                    existing_nullable=False, server_default=CURRENT)
    op.execute(f"""
        UPDATE user_profiles SET excluded_categories = '{CURRENT}'::jsonb
        WHERE excluded_categories @> '{PREVIOUS}'::jsonb
          AND excluded_categories <@ '{PREVIOUS}'::jsonb
    """)


def downgrade():
    op.execute("""
        UPDATE user_profiles SET excluded_categories = (
            SELECT COALESCE(jsonb_agg(category ORDER BY position), '[]'::jsonb)
            FROM jsonb_array_elements(excluded_categories) WITH ORDINALITY AS item(category, position)
            WHERE category <> '-36'::jsonb
        ) WHERE excluded_categories @> '[-36]'::jsonb
    """)
    op.alter_column('user_profiles', 'excluded_categories', existing_type=JSONB(),
                    existing_nullable=False, server_default=PREVIOUS)

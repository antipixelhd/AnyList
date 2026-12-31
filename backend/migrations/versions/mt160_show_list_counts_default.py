"""Default the private list-count preference to false."""

from alembic import op


revision = "mt160_show_list_counts_default"
down_revision = "mt159_person_tabs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Preserve an explicitly enabled value while making old and new rows
    # deterministic when the preference was absent.
    op.execute("""
        UPDATE user_settings
        SET preferences = CASE
            WHEN preferences IS NULL THEN '{"show_list_counts": false}'::jsonb
            ELSE preferences || '{"show_list_counts": false}'::jsonb
        END
        WHERE preferences IS NULL OR NOT (preferences ? 'show_list_counts')
    """)
    op.execute("""
        ALTER TABLE user_settings
        ALTER COLUMN preferences SET DEFAULT '{"show_list_counts": false}'::jsonb
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE user_settings ALTER COLUMN preferences DROP DEFAULT")

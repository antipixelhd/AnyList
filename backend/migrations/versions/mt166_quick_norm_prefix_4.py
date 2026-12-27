"""Pre-sort four-character normalized title prefixes for quick search."""

from alembic import op


revision = "mt166_quick_norm_prefix_4"
down_revision = "mt165_search_ram_completion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_cts_quick_norm_4
        ON catalogue_title_search (kind, left(name_norm, 4), quick_weight DESC, entity_id)
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_cts_quick_norm_4")

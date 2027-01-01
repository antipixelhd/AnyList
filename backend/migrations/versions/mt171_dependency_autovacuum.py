"""Start dependency cleanup before the 15% dead-row health warning."""

from alembic import op

revision = "mt171_dependency_autovacuum"
down_revision = "mt170_browse_deep_keyset_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL scales against estimated live rows. At 15% of live rows,
    # dead rows are about 13% of the total on this large, high-churn table.
    op.execute("""
        ALTER TABLE read_model_document_dependencies
        SET (autovacuum_vacuum_scale_factor = 0.15)
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE read_model_document_dependencies
        RESET (autovacuum_vacuum_scale_factor)
    """)

"""Deployment-owned cursors and durable review queue for optional mirror imports."""
from alembic import op

revision = "mt172_mirror_delivery"
down_revision = "mt171_dependency_autovacuum"
branch_labels = None
depends_on = None
online_migration = True


def upgrade():
    op.execute("""CREATE TABLE mirror_delivery (
        stream text PRIMARY KEY, owner bigint NOT NULL DEFAULT 0, generation bigint NOT NULL DEFAULT 0,
        checksum text NOT NULL DEFAULT '', cursor bigint NOT NULL DEFAULT 0, high bigint NOT NULL DEFAULT 0,
        identity_cursor bigint NOT NULL DEFAULT 0, checked timestamptz, progressed timestamptz,
        stats jsonb NOT NULL DEFAULT '{}')""")
    op.execute("""CREATE TABLE mirror_holds (
        stream text REFERENCES mirror_delivery ON DELETE CASCADE, key text NOT NULL,
        seq bigint NOT NULL, reason text NOT NULL, evidence jsonb NOT NULL,
        since timestamptz NOT NULL DEFAULT now(), retried timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (stream,key))""")
    op.execute("CREATE INDEX mirror_retry ON mirror_holds (stream,retried)")


def downgrade():
    op.execute("DROP TABLE mirror_holds")
    op.execute("DROP TABLE mirror_delivery")

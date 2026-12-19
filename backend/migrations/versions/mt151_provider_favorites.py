"""add independent provider favorite synchronization flags"""

from alembic import op
import sqlalchemy as sa

revision = "mt151_provider_favorites"
down_revision = "mt150_read_model_field_scopes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("collection_files", sa.Column("library_member", sa.Boolean(), nullable=False, server_default="false"))
    for name in ("trakt_sync_favorites", "trakt_push_favorites"):
        op.add_column("user_settings", sa.Column(name, sa.Boolean(), nullable=False, server_default="false"))
    op.create_table("favorite_sync",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("media_id", sa.Integer(), sa.ForeignKey("media.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("observed", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column("pending", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column("changed_at", sa.DateTime()),
        sa.Column("attempted_at", sa.DateTime()))
    # Existing server-scan consent is not permission to create a personal playlist.
    op.execute("UPDATE media_server_connections SET sync_collection=false WHERE type IN ('jellyfin','emby','plex')")
    op.execute("UPDATE scrobble_connections SET sync_collection=false")

    op.add_column("media_server_connections", sa.Column("sync_favorites", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("media_server_connections", sa.Column("push_favorites", sa.Boolean(), nullable=False, server_default="false"))


def downgrade() -> None:
    op.drop_table("favorite_sync")
    op.drop_column("collection_files", "library_member")
    for name in ("trakt_sync_favorites", "trakt_push_favorites"):
        op.drop_column("user_settings", name)
    op.drop_column("media_server_connections", "push_favorites")
    op.drop_column("media_server_connections", "sync_favorites")

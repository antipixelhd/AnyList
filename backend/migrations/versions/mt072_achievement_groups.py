"""Persist Steam achievement DLC group metadata and repair legacy icon hosts."""
from alembic import op
import sqlalchemy as sa

revision = 'mt072_achievement_groups'
down_revision = 'mt157_profile_game_summary'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('game_achievements', sa.Column('group_id', sa.String(200), nullable=True))
    op.add_column('game_achievements', sa.Column('group_name', sa.String(500), nullable=True))
    op.execute("""
        UPDATE game_achievements
        SET icon_url = CASE WHEN icon_url LIKE 'https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/%'
                              OR icon_url LIKE 'https://steamcommunity-a.akamaihd.net/steamcommunity/public/images/apps/%'
                       THEN 'https://shared.fastly.steamstatic.com/community_assets/images/apps/' || app_id || '/' || split_part(icon_url, '/', 9) ELSE icon_url END,
            locked_icon_url = CASE WHEN locked_icon_url LIKE 'https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/%'
                              OR locked_icon_url LIKE 'https://steamcommunity-a.akamaihd.net/steamcommunity/public/images/apps/%'
                       THEN 'https://shared.fastly.steamstatic.com/community_assets/images/apps/' || app_id || '/' || split_part(locked_icon_url, '/', 9) ELSE locked_icon_url END
        WHERE icon_url LIKE 'https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/%'
           OR locked_icon_url LIKE 'https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/%'
    """)

def downgrade():
    op.drop_column('game_achievements', 'group_name')
    op.drop_column('game_achievements', 'group_id')

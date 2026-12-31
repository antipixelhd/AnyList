"""Allow tenth-point personal game scores.

Revision ID: mt169_allow_tenth_scores
Revises: mt168_user_state_ram_notify
"""

from alembic import op


revision = "mt169_allow_tenth_scores"
down_revision = "mt168_user_state_ram_notify"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("ck_game_entry_score", "game_entries", type_="check")
    op.create_check_constraint(
        "ck_game_entry_score", "game_entries", "score IS NULL OR (score >= 0.1 AND score <= 10)"
    )
    op.drop_constraint("ck_game_child_score", "game_child_states", type_="check")
    op.create_check_constraint(
        "ck_game_child_score", "game_child_states", "score IS NULL OR (score >= 0.1 AND score <= 10)"
    )


def downgrade():
    op.drop_constraint("ck_game_entry_score", "game_entries", type_="check")
    op.create_check_constraint(
        "ck_game_entry_score", "game_entries", "score IS NULL OR (score >= 0.5 AND score <= 10)"
    )
    op.drop_constraint("ck_game_child_score", "game_child_states", type_="check")
    op.create_check_constraint(
        "ck_game_child_score", "game_child_states", "score IS NULL OR (score >= 0.5 AND score <= 10)"
    )

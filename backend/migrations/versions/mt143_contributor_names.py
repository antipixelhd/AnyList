"""Keep surname and common four-letter lookups bounded."""
from alembic import op

revision = 'mt143_contributor_names'
down_revision = 'mt142_contributor_ranks'
branch_labels = depends_on = None


def upgrade():
    for count in ('work_count', 'game_work_count'):
        for field, expression in (('last', "lower(split_part(name,' ',-1))"),
                                  ('4', 'left(lower(name),4)')):
            op.execute(f"""CREATE INDEX ix_name_{field}_{count} ON catalogue_contributor_search
                (kind,{expression},{count} DESC,entity_id) WHERE {count}>0""")
    op.execute("""CREATE INDEX ix_contributor_rank_expiry ON contributor_rank(valid_until,entity_id)
        WHERE valid_until IS NOT NULL""")


def downgrade():
    op.execute('DROP INDEX ix_contributor_rank_expiry')
    for count in ('work_count', 'game_work_count'):
        for field in ('last', '4'):
            op.execute(f'DROP INDEX ix_name_{field}_{count}')

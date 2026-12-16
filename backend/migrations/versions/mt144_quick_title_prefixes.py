"""Popularity-ordered short title completions for the first local response."""
from alembic import op

revision = 'mt144_quick_title_prefixes'
down_revision = 'mt143_contributor_names'
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE FUNCTION quick_title_weight(kind text, attrs jsonb) RETURNS double precision
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT CASE WHEN jsonb_typeof(value)='number' THEN value::double precision ELSE 0 END
            FROM (SELECT attrs->(CASE WHEN kind='game' THEN 'rating_count' ELSE 'popularity' END) AS value) t
        $$""")
    for size in (2, 3, 4):
        op.execute(f"""CREATE INDEX ix_quick_title_{size} ON catalogue_entities
            (kind,left(lower(name),{size}),quick_title_weight(kind,attributes) DESC,id)
            WHERE kind IN ('movie','series','game')""")
    op.execute("""CREATE INDEX ix_quick_title_long ON catalogue_entities
        (kind,lower(name) text_pattern_ops) WHERE kind IN ('movie','series','game')""")


def downgrade():
    for size in (2, 3, 4, 'long'):
        op.execute(f'DROP INDEX ix_quick_title_{size}')
    op.execute('DROP FUNCTION quick_title_weight(text,jsonb)')

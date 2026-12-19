"""Index two-character searches that have no trigrams for a substring lookup."""
from alembic import op

revision = 'mt140_short_title_search'
down_revision = 'mt139_catalogue_alias_search'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE FUNCTION anylist_title_pairs(value text) RETURNS text[]
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT ARRAY(SELECT substr(lower(value), pos, 2)
                         FROM generate_series(1, length(lower(value)) - 1) pos)
        $$
    """)
    op.execute("""
        CREATE INDEX ix_catalogue_title_pairs ON catalogue_entities USING gin (
            anylist_title_pairs(name),
            anylist_title_pairs(coalesce(attributes->>'original_title', attributes->>'original_name')),
            anylist_title_pairs(attributes->>'aliases'),
            anylist_title_pairs(coalesce(attributes->>'former_names', '') || ' ' ||
                                coalesce(attributes->>'alternative_names', ''))
        ) WHERE kind IN ('movie', 'series', 'game')
    """)


def downgrade():
    op.execute("DROP INDEX ix_catalogue_title_pairs")
    op.execute("DROP FUNCTION anylist_title_pairs(text)")

"""add partial indexes for fast local staff and studio browse directories"""

from alembic import op

revision = "mt152_contributor_browse_indexes"
down_revision = "mt151_provider_favorites"
branch_labels = None
depends_on = None

_POP_ANIME = (
    "GREATEST("
    "COALESCE(((facts->'actor+anime'->>4)::double precision), 0::double precision), "
    "COALESCE(((facts->'staff+anime'->>4)::double precision), 0::double precision))"
)
_POP_NO_ANIME = (
    "GREATEST("
    "COALESCE(((facts->'actor'->>4)::double precision), 0::double precision), "
    "COALESCE(((facts->'staff'->>4)::double precision), 0::double precision))"
)


def upgrade() -> None:
    op.execute(f"""
        CREATE INDEX IF NOT EXISTS ix_contributor_rank_person_pop_anime
        ON contributor_rank (({_POP_ANIME}) DESC, entity_id)
        WHERE ({_POP_ANIME}) > 0::double precision
    """)
    op.execute(f"""
        CREATE INDEX IF NOT EXISTS ix_contributor_rank_person_pop
        ON contributor_rank (({_POP_NO_ANIME}) DESC, entity_id)
        WHERE ({_POP_NO_ANIME}) > 0::double precision
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_catalogue_entities_person_birthday_md
        ON catalogue_entities (right(attributes->>'birthday', 5), id)
        WHERE kind = 'person'
          AND canonical_person_id IS NULL
          AND (attributes->>'birthday') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_contributor_search_studio_all_credits
        ON catalogue_contributor_search (((work_count + game_work_count)) DESC, lower(name), entity_id)
        WHERE kind = 'organization' AND (work_count > 0 OR game_work_count > 0)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_contributor_search_studio_screen_credits
        ON catalogue_contributor_search (work_count DESC, lower(name), entity_id)
        WHERE kind = 'organization' AND work_count > 0
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_contributor_search_studio_game_credits
        ON catalogue_contributor_search (game_work_count DESC, lower(name), entity_id)
        WHERE kind = 'organization' AND game_work_count > 0
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_contributor_search_studio_name
        ON catalogue_contributor_search (lower(name), entity_id)
        WHERE kind = 'organization' AND (work_count > 0 OR game_work_count > 0)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_contributor_search_person_game_works
        ON catalogue_contributor_search (game_work_count DESC, lower(name), entity_id)
        WHERE kind = 'person' AND game_work_count > 0
    """)


def downgrade() -> None:
    for name in (
        "ix_contributor_search_person_game_works",
        "ix_contributor_search_studio_name",
        "ix_contributor_search_studio_game_credits",
        "ix_contributor_search_studio_screen_credits",
        "ix_contributor_search_studio_all_credits",
        "ix_catalogue_entities_person_birthday_md",
        "ix_contributor_rank_person_pop",
        "ix_contributor_rank_person_pop_anime",
    ):
        op.execute(f"DROP INDEX IF EXISTS {name}")

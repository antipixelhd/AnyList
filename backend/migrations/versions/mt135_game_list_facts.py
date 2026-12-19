"""Maintain compact catalogue facts shared by Games list windows."""

from alembic import op

revision = 'mt135_game_list_facts'
down_revision = 'mt134_movie_list_facts'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE game_list_facts (
            id integer PRIMARY KEY REFERENCES catalogue_entities(id) ON UPDATE CASCADE ON DELETE CASCADE,
            title text NOT NULL,
            year text,
            genres text[] NOT NULL
        )
    """)
    op.execute("""
        CREATE FUNCTION game_list_catalogue_facts(game_name text, data jsonb)
        RETURNS TABLE(title text, year text, genres text[])
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT lower(game_name), left(data->>'release_date', 4), ARRAY(
                SELECT genre #>> '{}' FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(data->'genres') = 'array' THEN data->'genres' ELSE '[]' END
                ) genre WHERE jsonb_typeof(genre) = 'string'
            )
        $$
    """)
    op.execute("""
        CREATE FUNCTION refresh_game_list_facts() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.kind <> 'game' THEN
                IF TG_OP = 'UPDATE' THEN
                    IF OLD.kind = 'game' THEN
                        DELETE FROM game_list_facts WHERE id=NEW.id;
                    END IF;
                END IF;
                RETURN NULL;
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF ROW(OLD.kind, OLD.name, OLD.attributes->'release_date', OLD.attributes->'genres')
                   IS NOT DISTINCT FROM
                   ROW(NEW.kind, NEW.name, NEW.attributes->'release_date', NEW.attributes->'genres') THEN
                    RETURN NULL;
                END IF;
            END IF;
            INSERT INTO game_list_facts (id,title,year,genres)
            SELECT NEW.id, f.* FROM game_list_catalogue_facts(NEW.name, NEW.attributes) f
            ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title, year=EXCLUDED.year, genres=EXCLUDED.genres
            WHERE ROW(game_list_facts.title, game_list_facts.year, game_list_facts.genres)
                IS DISTINCT FROM ROW(EXCLUDED.title, EXCLUDED.year, EXCLUDED.genres);
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER capture_game_list_facts
        AFTER INSERT OR UPDATE OF kind, name, attributes ON catalogue_entities
        FOR EACH ROW EXECUTE FUNCTION refresh_game_list_facts()
    """)
    # Creating the trigger fences catalogue writes until the backfill commits.
    op.execute("""
        INSERT INTO game_list_facts (id,title,year,genres)
        SELECT c.id, f.* FROM catalogue_entities c
        CROSS JOIN LATERAL game_list_catalogue_facts(c.name, c.attributes) f
        WHERE c.kind='game'
    """)
    op.execute("ANALYZE game_list_facts")


def downgrade():
    op.execute("DROP TRIGGER capture_game_list_facts ON catalogue_entities")
    op.execute("DROP FUNCTION refresh_game_list_facts()")
    op.execute("DROP FUNCTION game_list_catalogue_facts(text,jsonb)")
    op.execute("DROP TABLE game_list_facts")

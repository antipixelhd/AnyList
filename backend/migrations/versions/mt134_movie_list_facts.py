"""Maintain compact catalogue facts shared by authorized movie lists."""

from alembic import op

revision = 'mt134_movie_list_facts'
down_revision = 'mt133_awards_show_exclusion'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE movie_list_facts (
            id integer PRIMARY KEY REFERENCES media(id) ON UPDATE CASCADE ON DELETE CASCADE,
            title text NOT NULL,
            year text,
            genres text[] NOT NULL,
            anime boolean NOT NULL
        )
    """)
    op.execute("""
        CREATE FUNCTION movie_list_catalogue_facts(movie_title text, release_date text, data jsonb)
        RETURNS TABLE(title text, year text, genres text[], anime boolean)
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT lower(movie_title),
                   CASE WHEN left(release_date,4) ~ '^[0-9]{4}$' THEN left(release_date,4) END,
                   names,
                   EXISTS (SELECT FROM unnest(names) g WHERE lower(g)='animation') AND (
                       coalesce(data->>'original_language'='ja',false) OR
                       EXISTS (SELECT FROM jsonb_array_elements_text(
                           CASE WHEN jsonb_typeof(data->'origin_country')='array'
                                THEN data->'origin_country' ELSE '[]' END) c WHERE upper(c)='JP') OR
                       EXISTS (SELECT FROM jsonb_array_elements(
                           CASE WHEN jsonb_typeof(data->'production_countries')='array'
                                THEN data->'production_countries' ELSE '[]' END) c WHERE upper(c->>'iso_3166_1')='JP'))
            FROM (SELECT ARRAY(
                SELECT CASE WHEN jsonb_typeof(g)='string' THEN g #>> '{}' ELSE g->>'name' END
                FROM jsonb_array_elements(CASE WHEN jsonb_typeof(data->'genres')='array'
                                               THEN data->'genres' ELSE '[]' END) g
                WHERE jsonb_typeof(g)='string' OR (jsonb_typeof(g->'name')='string' AND g->>'name'<>'')
            ) AS names) AS genre_names
        $$
    """)
    op.execute("""
        CREATE FUNCTION refresh_movie_list_facts() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.media_type <> 'movie' THEN
                IF TG_OP = 'UPDATE' THEN
                    IF OLD.media_type = 'movie' THEN
                        DELETE FROM movie_list_facts WHERE id=NEW.id;
                    END IF;
                END IF;
                RETURN NULL;
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF ROW(OLD.media_type, OLD.title, OLD.release_date,
                       OLD.tmdb_data->'genres', OLD.tmdb_data->'original_language',
                       OLD.tmdb_data->'origin_country', OLD.tmdb_data->'production_countries')
                   IS NOT DISTINCT FROM
                   ROW(NEW.media_type, NEW.title, NEW.release_date,
                       NEW.tmdb_data->'genres', NEW.tmdb_data->'original_language',
                       NEW.tmdb_data->'origin_country', NEW.tmdb_data->'production_countries') THEN
                    RETURN NULL;
                END IF;
            END IF;
            INSERT INTO movie_list_facts (id,title,year,genres,anime)
            SELECT NEW.id, f.* FROM movie_list_catalogue_facts(NEW.title, NEW.release_date, NEW.tmdb_data) f
            ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title, year=EXCLUDED.year,
                genres=EXCLUDED.genres, anime=EXCLUDED.anime
            WHERE ROW(movie_list_facts.title, movie_list_facts.year, movie_list_facts.genres, movie_list_facts.anime)
                  IS DISTINCT FROM ROW(EXCLUDED.title, EXCLUDED.year, EXCLUDED.genres, EXCLUDED.anime);
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER capture_movie_list_facts
        AFTER INSERT OR UPDATE OF media_type, title, release_date, tmdb_data ON media
        FOR EACH ROW EXECUTE FUNCTION refresh_movie_list_facts()
    """)
    # Creating the trigger fences concurrent writes through the backfill.
    op.execute("""
        INSERT INTO movie_list_facts (id,title,year,genres,anime)
        SELECT m.id, f.* FROM media m
        CROSS JOIN LATERAL movie_list_catalogue_facts(m.title, m.release_date, m.tmdb_data) f
        WHERE m.media_type='movie'
    """)
    op.execute("ANALYZE movie_list_facts")


def downgrade():
    op.execute("DROP TRIGGER capture_movie_list_facts ON media")
    op.execute("DROP FUNCTION refresh_movie_list_facts()")
    op.execute("DROP FUNCTION movie_list_catalogue_facts(text,text,jsonb)")
    op.execute("DROP TABLE movie_list_facts")

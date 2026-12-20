"""Add compact facts for fast local movie and series title search."""

from alembic import op


revision = "mt156_screen_search_fast"
down_revision = "mt155_contributor_search_fast"
branch_labels = None
depends_on = None


_FACT_FIELDS = """
    id, media_type, adult, is_anime, title, original_title, title_lower,
    original_title_lower, release_date, status, runtime, tmdb_popularity,
    tmdb_vote_count, tmdb_vote_average, imdb_votes, imdb_rank, imdb_rating,
    genre_ids, genre_names, has_awards_show, has_release
"""


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    # mt110's statement trigger used the jsonb subtraction operator directly.
    # PostgreSQL raises for a scalar jsonb value, which is valid legacy data.
    op.execute("""
        CREATE OR REPLACE FUNCTION series_detail_sources_0_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE source record;
        BEGIN
            FOR source IN (
                WITH titles AS (
                    SELECT b.* FROM before_rows b LEFT JOIN after_rows a USING (id)
                    WHERE ROW(b.media_type, b.tmdb_id, b.tvdb_id, b.imdb_id, b.title,
                              b.original_title, b.overview, b.poster_path, b.backdrop_path,
                              b.release_date, b.runtime, b.tmdb_rating, b.imdb_rating,
                              b.rt_critic_score, b.rt_audience_score, b.tagline, b.status,
                              b.adult, CASE WHEN jsonb_typeof(b.tmdb_data) = 'object'
                                           THEN b.tmdb_data - ARRAY[
                                             'tracking_catalogue_refreshed_at', 'tracking_episode_ids',
                                             'tracking_episode_details_version', 'tracking_tvdb_airtime_checked',
                                             'tracking_import_episode_media_ids', 'tracking_special_episode_ids',
                                             'tracking_tmdb_overview'] ELSE b.tmdb_data END)
                           IS DISTINCT FROM
                           ROW(a.media_type, a.tmdb_id, a.tvdb_id, a.imdb_id, a.title,
                              a.original_title, a.overview, a.poster_path, a.backdrop_path,
                              a.release_date, a.runtime, a.tmdb_rating, a.imdb_rating,
                              a.rt_critic_score, a.rt_audience_score, a.tagline, a.status,
                              a.adult, CASE WHEN jsonb_typeof(a.tmdb_data) = 'object'
                                           THEN a.tmdb_data - ARRAY[
                                             'tracking_catalogue_refreshed_at', 'tracking_episode_ids',
                                             'tracking_episode_details_version', 'tracking_tvdb_airtime_checked',
                                             'tracking_import_episode_media_ids', 'tracking_special_episode_ids',
                                             'tracking_tmdb_overview'] ELSE a.tmdb_data END)
                    UNION ALL
                    SELECT a.* FROM after_rows a LEFT JOIN before_rows b USING (id)
                    WHERE ROW(b.media_type, b.tmdb_id, b.tvdb_id, b.imdb_id, b.title,
                              b.original_title, b.overview, b.poster_path, b.backdrop_path,
                              b.release_date, b.runtime, b.tmdb_rating, b.imdb_rating,
                              b.rt_critic_score, b.rt_audience_score, b.tagline, b.status,
                              b.adult, CASE WHEN jsonb_typeof(b.tmdb_data) = 'object'
                                           THEN b.tmdb_data - ARRAY[
                                             'tracking_catalogue_refreshed_at', 'tracking_episode_ids',
                                             'tracking_episode_details_version', 'tracking_tvdb_airtime_checked',
                                             'tracking_import_episode_media_ids', 'tracking_special_episode_ids',
                                             'tracking_tmdb_overview'] ELSE b.tmdb_data END)
                           IS DISTINCT FROM
                           ROW(a.media_type, a.tmdb_id, a.tvdb_id, a.imdb_id, a.title,
                              a.original_title, a.overview, a.poster_path, a.backdrop_path,
                              a.release_date, a.runtime, a.tmdb_rating, a.imdb_rating,
                              a.rt_critic_score, a.rt_audience_score, a.tagline, a.status,
                              a.adult, CASE WHEN jsonb_typeof(a.tmdb_data) = 'object'
                                           THEN a.tmdb_data - ARRAY[
                                             'tracking_catalogue_refreshed_at', 'tracking_episode_ids',
                                             'tracking_episode_details_version', 'tracking_tvdb_airtime_checked',
                                             'tracking_import_episode_media_ids', 'tracking_special_episode_ids',
                                             'tracking_tmdb_overview'] ELSE a.tmdb_data END)
                ), episodes AS (
                    SELECT b.* FROM before_rows b LEFT JOIN after_rows a USING (id)
                    WHERE ROW(b.media_type, b.show_id, b.season_number, b.episode_number,
                              b.title, b.release_date, b.runtime, b.poster_path, b.tmdb_id,
                              b.tvdb_id, b.tmdb_data->'tracking_import_released',
                              b.tmdb_data->'still_path') IS DISTINCT FROM
                          ROW(a.media_type, a.show_id, a.season_number, a.episode_number,
                              a.title, a.release_date, a.runtime, a.poster_path, a.tmdb_id,
                              a.tvdb_id, a.tmdb_data->'tracking_import_released',
                              a.tmdb_data->'still_path')
                    UNION ALL
                    SELECT a.* FROM after_rows a LEFT JOIN before_rows b USING (id)
                    WHERE ROW(b.media_type, b.show_id, b.season_number, b.episode_number,
                              b.title, b.release_date, b.runtime, b.poster_path, b.tmdb_id,
                              b.tvdb_id, b.tmdb_data->'tracking_import_released',
                              b.tmdb_data->'still_path') IS DISTINCT FROM
                          ROW(a.media_type, a.show_id, a.season_number, a.episode_number,
                              a.title, a.release_date, a.runtime, a.poster_path, a.tmdb_id,
                              a.tvdb_id, a.tmdb_data->'tracking_import_released',
                              a.tmdb_data->'still_path')
                )
                SELECT 'series_media' AS scope, c.id::bigint AS id,
                       NOT EXISTS (SELECT 1 FROM after_rows a WHERE a.id = c.id AND a.media_type = 'series') AS deleted
                FROM titles c WHERE c.media_type = 'series'
                UNION
                SELECT 'series_episode_rows', (e.show_id::bigint << 32) + e.season_number, false
                FROM episodes e WHERE e.media_type = 'episode' AND e.show_id IS NOT NULL AND e.season_number > 0
                ORDER BY scope, id
            ) LOOP
                PERFORM read_model_bump_source(source.scope, source.id, source.deleted);
            END LOOP;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TABLE media_search_facts (
            id integer PRIMARY KEY REFERENCES media(id) ON UPDATE CASCADE ON DELETE CASCADE,
            media_type mediatype NOT NULL,
            adult boolean NOT NULL,
            is_anime boolean NOT NULL,
            title text NOT NULL,
            original_title text,
            title_lower text NOT NULL,
            original_title_lower text,
            release_date text,
            status text,
            runtime double precision,
            tmdb_popularity double precision,
            tmdb_vote_count double precision,
            tmdb_vote_average double precision,
            imdb_votes double precision,
            imdb_rank double precision,
            imdb_rating double precision,
            genre_ids integer[] NOT NULL DEFAULT '{}',
            genre_names text[] NOT NULL DEFAULT '{}',
            has_awards_show boolean NOT NULL DEFAULT false,
            has_release boolean NOT NULL DEFAULT false
        )
    """)
    op.execute("""
        CREATE FUNCTION media_search_fact_values(media_title text, media_original_title text,
            media_release_date text, media_runtime double precision, media_type mediatype,
            media_status text, media_adult boolean, media_anime boolean, data jsonb)
        RETURNS TABLE(title text, original_title text, title_lower text, original_title_lower text,
            tmdb_popularity double precision, tmdb_vote_count double precision,
            tmdb_vote_average double precision, imdb_votes double precision, imdb_rank double precision,
            imdb_rating double precision, genre_ids integer[], genre_names text[],
            has_awards_show boolean, has_release boolean)
        LANGUAGE sql STABLE PARALLEL SAFE AS $$
            WITH safe AS (SELECT CASE WHEN jsonb_typeof(data) = 'object' THEN data ELSE '{}'::jsonb END AS d),
            genres AS (
                SELECT coalesce((
                    SELECT array_agg(DISTINCT id_val ORDER BY id_val)
                    FROM (
                        SELECT (g->>'id')::integer AS id_val
                        FROM safe, LATERAL jsonb_array_elements(
                            CASE WHEN jsonb_typeof(d->'genres') = 'array' THEN d->'genres' ELSE '[]'::jsonb END
                        ) g
                        WHERE jsonb_typeof(g) = 'object' AND g->>'id' ~ '^[0-9]+$'
                        UNION
                        SELECT (gi #>> '{}')::integer AS id_val
                        FROM safe, LATERAL jsonb_array_elements(
                            CASE WHEN jsonb_typeof(d->'genre_ids') = 'array' THEN d->'genre_ids' ELSE '[]'::jsonb END
                        ) gi
                        WHERE jsonb_typeof(gi) = 'number' AND gi #>> '{}' ~ '^[0-9]+$'
                    ) all_ids
                ), '{}') AS ids,
                coalesce((
                    SELECT array_agg(DISTINCT name_val ORDER BY name_val)
                    FROM (
                        SELECT CASE WHEN jsonb_typeof(g) = 'string' THEN g #>> '{}' ELSE g->>'name' END AS name_val
                        FROM safe, LATERAL jsonb_array_elements(
                            CASE WHEN jsonb_typeof(d->'genres') = 'array' THEN d->'genres' ELSE '[]'::jsonb END
                        ) g
                    ) all_names
                    WHERE name_val IS NOT NULL AND name_val <> ''
                ), '{}') AS names
            ),
            numeric AS (SELECT d,
                CASE WHEN d->>'popularity' ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$' THEN (d->>'popularity')::double precision END AS popularity,
                CASE WHEN d->>'vote_count' ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$' THEN (d->>'vote_count')::double precision END AS vote_count,
                CASE WHEN d->>'vote_average' ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$' THEN (d->>'vote_average')::double precision END AS vote_average,
                CASE WHEN d#>>'{imdb,votes}' ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$' THEN (d#>>'{imdb,votes}')::double precision END AS imdb_votes,
                CASE WHEN d#>>'{imdb,popularity_rank}' ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$' THEN (d#>>'{imdb,popularity_rank}')::double precision END AS imdb_rank,
                CASE WHEN d#>>'{imdb,rating}' ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$' THEN (d#>>'{imdb,rating}')::double precision END AS imdb_rating
                FROM safe)
            SELECT media_title, media_original_title, lower(media_title), lower(media_original_title),
                   n.popularity, n.vote_count, coalesce(n.vote_average, NULL), n.imdb_votes, n.imdb_rank,
                   coalesce(n.imdb_rating, NULL), g.ids, g.names,
                   coalesce('Awards Show' = ANY(g.names) OR 'awards-show' = ANY(g.names) OR
                            jsonb_path_exists(n.d, '$.genres[*] ? (@.slug == "awards-show")'), false),
                   (jsonb_path_exists(n.d, '$.watch_providers.*.*[*] ? (@ != null)') OR
                    jsonb_path_exists(n.d, '$."watch/providers".results.*.*[*] ? (@ != null)') OR
                    (media_type = 'movie' AND (jsonb_path_exists(n.d, '$.theatrical_release_dates.*[*] ? (@ <= $today)',
                                               jsonb_build_object('today', current_date::text)) OR
                                               jsonb_path_exists(n.d, '$.theatrical_release_dates_by_country.*[*] ? (@ <= $today)',
                                               jsonb_build_object('today', current_date::text)) OR
                                               jsonb_path_exists(n.d, '$.release_dates.results[*].release_dates[*] ?
                                                   ((@.type == 2 || @.type == 3) && @.release_date < $tomorrow)',
                                               jsonb_build_object('tomorrow', (current_date + 1)::text)))))
            FROM numeric n CROSS JOIN genres g
        $$
    """)
    op.execute("""
        CREATE FUNCTION refresh_media_search_facts() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND NEW.media_type = OLD.media_type AND NEW.media_type NOT IN ('movie','series') THEN
                RETURN NULL;
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.media_type IN ('movie','series') AND NEW.media_type NOT IN ('movie','series') THEN
                DELETE FROM media_search_facts WHERE id = NEW.id;
                RETURN NULL;
            END IF;
            IF NEW.media_type NOT IN ('movie','series') THEN RETURN NULL; END IF;
            IF TG_OP = 'UPDATE' AND ROW(OLD.media_type, OLD.adult, OLD.is_anime, OLD.title, OLD.original_title,
                OLD.release_date, OLD.runtime, OLD.status, OLD.tmdb_rating, OLD.imdb_rating,
                CASE WHEN jsonb_typeof(OLD.tmdb_data)='object' THEN OLD.tmdb_data - ARRAY[
                    'backdrop_path','poster_path','overview','tagline','_anylist_backdrop','_anylist_images',
                    '_anylist_artwork_preview','tracking_catalogue_refreshed_at','tracking_episode_ids',
                    'tracking_episode_details_version','tracking_tvdb_airtime_checked','tracking_import_episode_media_ids',
                    'tracking_special_episode_ids','tracking_tmdb_overview'] ELSE OLD.tmdb_data END)
                IS NOT DISTINCT FROM ROW(NEW.media_type, NEW.adult, NEW.is_anime, NEW.title, NEW.original_title,
                NEW.release_date, NEW.runtime, NEW.status, NEW.tmdb_rating, NEW.imdb_rating,
                CASE WHEN jsonb_typeof(NEW.tmdb_data)='object' THEN NEW.tmdb_data - ARRAY[
                    'backdrop_path','poster_path','overview','tagline','_anylist_backdrop','_anylist_images',
                    '_anylist_artwork_preview','tracking_catalogue_refreshed_at','tracking_episode_ids',
                    'tracking_episode_details_version','tracking_tvdb_airtime_checked','tracking_import_episode_media_ids',
                    'tracking_special_episode_ids','tracking_tmdb_overview'] ELSE NEW.tmdb_data END) THEN
                RETURN NULL;
            END IF;
            INSERT INTO media_search_facts (id, media_type, adult, is_anime, title, original_title,
                title_lower, original_title_lower, release_date, status, runtime, tmdb_popularity,
                tmdb_vote_count, tmdb_vote_average, imdb_votes, imdb_rank, imdb_rating, genre_ids,
                genre_names, has_awards_show, has_release)
            SELECT NEW.id, NEW.media_type, NEW.adult, NEW.is_anime, NEW.title, NEW.original_title,
                f.title_lower, f.original_title_lower, NEW.release_date,
                coalesce(nullif((CASE WHEN jsonb_typeof(NEW.tmdb_data)='object' THEN NEW.tmdb_data ELSE '{}'::jsonb END)->>'status',''), NEW.status),
                nullif(coalesce(NEW.runtime, CASE WHEN jsonb_typeof(NEW.tmdb_data)='object' AND
                    NEW.tmdb_data->>'runtime' ~ '^[0-9]+([.][0-9]+)?$' THEN (NEW.tmdb_data->>'runtime')::double precision END), 0),
                f.tmdb_popularity,
                f.tmdb_vote_count, coalesce(f.tmdb_vote_average, NEW.tmdb_rating), f.imdb_votes,
                f.imdb_rank, coalesce(f.imdb_rating, NEW.imdb_rating), f.genre_ids, f.genre_names,
                f.has_awards_show, f.has_release
            FROM media_search_fact_values(NEW.title, NEW.original_title, NEW.release_date, NEW.runtime,
                NEW.media_type, NEW.status, NEW.adult, NEW.is_anime, NEW.tmdb_data) f
            ON CONFLICT (id) DO UPDATE SET media_type=EXCLUDED.media_type, adult=EXCLUDED.adult,
                is_anime=EXCLUDED.is_anime, title=EXCLUDED.title, original_title=EXCLUDED.original_title,
                title_lower=EXCLUDED.title_lower, original_title_lower=EXCLUDED.original_title_lower,
                release_date=EXCLUDED.release_date, status=EXCLUDED.status, runtime=EXCLUDED.runtime,
                tmdb_popularity=EXCLUDED.tmdb_popularity, tmdb_vote_count=EXCLUDED.tmdb_vote_count,
                tmdb_vote_average=EXCLUDED.tmdb_vote_average, imdb_votes=EXCLUDED.imdb_votes,
                imdb_rank=EXCLUDED.imdb_rank, imdb_rating=EXCLUDED.imdb_rating, genre_ids=EXCLUDED.genre_ids,
                genre_names=EXCLUDED.genre_names, has_awards_show=EXCLUDED.has_awards_show,
                has_release=EXCLUDED.has_release;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER capture_media_search_facts
        AFTER INSERT OR UPDATE OF media_type, adult, is_anime, title, original_title, release_date,
            runtime, status, tmdb_rating, imdb_rating, tmdb_data ON media
        FOR EACH ROW EXECUTE FUNCTION refresh_media_search_facts()
    """)
    op.execute(f"""
        INSERT INTO media_search_facts ({_FACT_FIELDS})
        SELECT m.id, m.media_type, m.adult, m.is_anime, m.title, m.original_title,
            f.title_lower, f.original_title_lower, m.release_date,
            coalesce(nullif((CASE WHEN jsonb_typeof(m.tmdb_data)='object' THEN m.tmdb_data ELSE '{{}}'::jsonb END)->>'status',''), m.status),
            nullif(coalesce(m.runtime, CASE WHEN jsonb_typeof(m.tmdb_data)='object' AND
                m.tmdb_data->>'runtime' ~ '^[0-9]+([.][0-9]+)?$' THEN (m.tmdb_data->>'runtime')::double precision END), 0),
            f.tmdb_popularity, f.tmdb_vote_count, coalesce(f.tmdb_vote_average, m.tmdb_rating),
            f.imdb_votes, f.imdb_rank, coalesce(f.imdb_rating, m.imdb_rating), f.genre_ids,
            f.genre_names, f.has_awards_show, f.has_release
        FROM media m
        CROSS JOIN LATERAL media_search_fact_values(m.title, m.original_title, m.release_date,
            m.runtime, m.media_type, m.status, m.adult, m.is_anime, m.tmdb_data) f
        WHERE m.media_type IN ('movie','series')
    """)
    op.execute("CREATE INDEX ix_media_search_facts_title_trgm ON media_search_facts USING gin (title gin_trgm_ops)")
    op.execute("CREATE INDEX ix_media_search_facts_original_title_trgm ON media_search_facts USING gin (original_title gin_trgm_ops)")
    op.execute("CREATE INDEX ix_media_search_facts_movie_title_gist ON media_search_facts USING gist (title gist_trgm_ops(siglen=64)) WHERE adult IS FALSE AND media_type = 'movie'")
    op.execute("CREATE INDEX ix_media_search_facts_series_title_gist ON media_search_facts USING gist (title gist_trgm_ops(siglen=64)) WHERE adult IS FALSE AND media_type = 'series'")
    op.execute("CREATE INDEX ix_media_search_facts_orig_title_gist ON media_search_facts USING gist (original_title gist_trgm_ops(siglen=64)) WHERE adult IS FALSE AND original_title IS NOT NULL AND original_title <> title")
    op.execute("CREATE INDEX ix_media_search_facts_type_title ON media_search_facts (media_type, title_lower) WHERE adult IS FALSE")
    op.execute("CREATE INDEX ix_media_search_facts_type_original_title ON media_search_facts (media_type, original_title_lower) WHERE adult IS FALSE")
    op.execute("CREATE INDEX ix_media_search_facts_type_popularity ON media_search_facts (media_type, tmdb_popularity DESC NULLS LAST, id) WHERE adult IS FALSE")
    op.execute("CREATE INDEX ix_media_search_facts_type_imdb_votes ON media_search_facts (media_type, imdb_votes DESC NULLS LAST, id) WHERE adult IS FALSE")
    op.execute("CREATE INDEX ix_media_search_facts_type_imdb_rank ON media_search_facts (media_type, imdb_rank ASC NULLS LAST, id) WHERE adult IS FALSE")
    op.execute("CREATE INDEX ix_media_search_facts_type_imdb_rating ON media_search_facts (media_type, imdb_rating DESC NULLS LAST, id) WHERE adult IS FALSE")
    op.execute("CREATE INDEX ix_media_search_facts_type_release ON media_search_facts (media_type, release_date, id) WHERE adult IS FALSE")
    op.execute("ANALYZE media_search_facts")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_media_search_facts_orig_title_gist")
    op.execute("DROP INDEX IF EXISTS ix_media_search_facts_series_title_gist")
    op.execute("DROP INDEX IF EXISTS ix_media_search_facts_movie_title_gist")
    op.execute("DROP TRIGGER IF EXISTS capture_media_search_facts ON media")
    op.execute("DROP FUNCTION IF EXISTS refresh_media_search_facts()")
    op.execute("DROP FUNCTION IF EXISTS media_search_fact_values(text,text,text,double precision,mediatype,text,boolean,boolean,jsonb)")
    op.execute("DROP TABLE IF EXISTS media_search_facts")

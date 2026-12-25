"""Beta performance pass: compact catalogue_title_search, missing indexes, trigger fixes, and RMSR compaction."""

from alembic import op


revision = "mt162_beta_performance_pass"
down_revision = "mt161_game_release_notifications"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    # ------------------------------------------------------------------
    # 1. Compact trigger-maintained catalogue_title_search table
    #    Isolates movie/series/game search (~461K compact rows, ~45 MB)
    #    from the 2.87M-row / 3.1 GB catalogue_entities + 1.0 GB
    #    catalogue_identities tables, with per-kind partial GIN indexes.
    # ------------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS catalogue_title_search (
            entity_id integer PRIMARY KEY REFERENCES catalogue_entities(id) ON DELETE CASCADE,
            kind varchar(16) NOT NULL,
            name varchar(500) NOT NULL,
            name_lower text NOT NULL,
            orig_name text,
            orig_lower text,
            aliases_text text,
            image_url text,
            tmdb_id bigint,
            tvdb_id bigint,
            igdb_id bigint,
            rank_weight double precision NOT NULL DEFAULT 0,
            hypes integer NOT NULL DEFAULT 0,
            vote_count integer NOT NULL DEFAULT 0,
            vote_average double precision,
            release_date text,
            runtime integer,
            game_class text,
            adult boolean NOT NULL DEFAULT false,
            source_active boolean NOT NULL DEFAULT true,
            igdb_deleted boolean NOT NULL DEFAULT false,
            mobile_only boolean NOT NULL DEFAULT false,
            has_version_parent boolean NOT NULL DEFAULT false,
            platform_ids integer[] NOT NULL DEFAULT '{}'::integer[],
            genre_ids integer[] NOT NULL DEFAULT '{}'::integer[],
            card jsonb NOT NULL DEFAULT '{}'::jsonb
        )
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION cts_extract_int_array(val jsonb) RETURNS integer[]
        LANGUAGE sql IMMUTABLE AS $$
            SELECT COALESCE(
                ARRAY(
                    SELECT DISTINCT x::integer
                    FROM jsonb_array_elements_text(
                        CASE WHEN jsonb_typeof(val) = 'array' THEN val ELSE '[]'::jsonb END
                    ) AS x
                    WHERE x ~ '^[0-9]+$'
                ),
                '{}'::integer[]
            );
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION cts_extract_obj_ids(val jsonb) RETURNS integer[]
        LANGUAGE sql IMMUTABLE AS $$
            SELECT COALESCE(
                ARRAY(
                    SELECT DISTINCT (el->>'id')::integer
                    FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(val) = 'array' THEN val ELSE '[]'::jsonb END
                    ) AS el
                    WHERE jsonb_typeof(el) = 'object' AND (el->>'id') ~ '^[0-9]+$'
                ),
                '{}'::integer[]
            );
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION cts_extract_game_genre_ids(attrs jsonb) RETURNS integer[]
        LANGUAGE sql IMMUTABLE AS $$
            SELECT COALESCE(
                ARRAY(
                    SELECT DISTINCT split_part(v, ':', 2)::integer
                    FROM jsonb_each_text(
                        CASE WHEN jsonb_typeof(attrs->'genre_filters') = 'object'
                             THEN attrs->'genre_filters' ELSE '{}'::jsonb END
                    ) AS kv(k, v)
                    WHERE v ~ '^igdb\\.genre:[0-9]+$'
                ),
                '{}'::integer[]
            );
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION cts_sync_entity(p_entity_id integer) RETURNS void
        LANGUAGE plpgsql AS $$
        DECLARE
            e record;
            v_tmdb bigint;
            v_tvdb bigint;
            v_igdb bigint;
            v_orig text;
            v_aliases text;
            v_rank double precision;
            v_hypes integer;
            v_votes integer;
            v_avg double precision;
            v_rel text;
            v_rt integer;
            v_plats integer[];
            v_genres integer[];
            v_card jsonb;
        BEGIN
            SELECT id, kind, name, image_url, attributes INTO e
            FROM catalogue_entities WHERE id = p_entity_id;

            IF NOT FOUND OR e.kind NOT IN ('movie', 'series', 'game') THEN
                DELETE FROM catalogue_title_search WHERE entity_id = p_entity_id;
                RETURN;
            END IF;

            IF e.kind IN ('movie', 'series') THEN
                SELECT (external_id)::bigint INTO v_tmdb
                FROM catalogue_identities
                WHERE entity_id = p_entity_id AND namespace = 'tmdb.' || e.kind
                  AND external_id ~ '^[0-9]{1,10}$'
                ORDER BY id DESC LIMIT 1;

                SELECT (external_id)::bigint INTO v_tvdb
                FROM catalogue_identities
                WHERE entity_id = p_entity_id AND namespace = 'tvdb.' || e.kind
                  AND external_id ~ '^[0-9]{1,10}$'
                ORDER BY id DESC LIMIT 1;

                v_orig := NULLIF(COALESCE(e.attributes->>'original_title', e.attributes->>'original_name'), '');
                v_aliases := NULLIF(e.attributes->>'aliases', '');
                v_rank := CASE WHEN jsonb_typeof(e.attributes->'popularity') = 'number'
                               THEN (e.attributes->>'popularity')::double precision ELSE 0 END;
                v_votes := CASE WHEN jsonb_typeof(e.attributes->'vote_count') = 'number'
                                THEN (e.attributes->>'vote_count')::integer ELSE 0 END;
                v_avg := CASE WHEN jsonb_typeof(e.attributes->'vote_average') = 'number'
                              THEN (e.attributes->>'vote_average')::double precision ELSE NULL END;
                v_hypes := 0;
                v_rel := COALESCE(e.attributes->>'release_date', e.attributes->>'first_air_date');
                v_rt := CASE WHEN jsonb_typeof(e.attributes->'runtime') = 'number'
                             THEN (e.attributes->>'runtime')::integer ELSE NULL END;
                v_plats := '{}'::integer[];
                v_genres := CASE
                    WHEN jsonb_typeof(e.attributes->'genre_ids') = 'array' AND jsonb_array_length(e.attributes->'genre_ids') > 0
                        THEN cts_extract_int_array(e.attributes->'genre_ids')
                    ELSE cts_extract_obj_ids(e.attributes->'genres')
                END;
                v_card := jsonb_strip_nulls(jsonb_build_object(
                    'original_title', e.attributes->'original_title',
                    'original_name', e.attributes->'original_name',
                    'aliases', e.attributes->'aliases',
                    'genres', e.attributes->'genres',
                    'genre_ids', e.attributes->'genre_ids',
                    'original_language', e.attributes->'original_language',
                    'origin_country', e.attributes->'origin_country',
                    'origin_countries', e.attributes->'origin_countries',
                    'countries', e.attributes->'countries',
                    'production_countries', e.attributes->'production_countries'
                ));
            ELSE
                SELECT (external_id)::bigint INTO v_igdb
                FROM catalogue_identities
                WHERE entity_id = p_entity_id AND namespace = 'igdb.game'
                  AND external_id ~ '^[0-9]{1,10}$'
                ORDER BY (external_id = e.attributes->>'igdb_id') DESC NULLS LAST, id ASC
                LIMIT 1;

                v_orig := NULL;
                v_aliases := NULLIF(
                    btrim(COALESCE(e.attributes->>'former_names', '') || ' ' || COALESCE(e.attributes->>'alternative_names', '')),
                    ''
                );
                v_rank := CASE WHEN (e.attributes->>'rating_count') ~ '^[0-9]+$'
                               THEN (e.attributes->>'rating_count')::double precision ELSE 0 END;
                v_hypes := CASE WHEN (e.attributes->>'hypes') ~ '^[0-9]+$'
                                THEN (e.attributes->>'hypes')::integer ELSE 0 END;
                v_votes := v_rank::integer;
                v_avg := CASE WHEN jsonb_typeof(e.attributes->'total_rating') = 'number'
                              THEN (e.attributes->>'total_rating')::double precision ELSE NULL END;
                v_rel := e.attributes->>'release_date';
                v_rt := NULL;
                v_plats := cts_extract_obj_ids(e.attributes->'platforms');
                v_genres := cts_extract_game_genre_ids(e.attributes);
                v_card := jsonb_strip_nulls(jsonb_build_object(
                    'igdb_id', e.attributes->'igdb_id',
                    'igdb_slug', e.attributes->'igdb_slug',
                    'former_names', e.attributes->'former_names',
                    'alternative_names', e.attributes->'alternative_names',
                    'genres', e.attributes->'genres',
                    'genre_filters', e.attributes->'genre_filters',
                    'platforms', e.attributes->'platforms',
                    'game_class', e.attributes->'game_class',
                    'game_type', e.attributes->'game_type',
                    'category', e.attributes->'category',
                    'ports', e.attributes->'ports',
                    'themes', e.attributes->'themes',
                    'erotic', e.attributes->'erotic',
                    'release_date', e.attributes->'release_date',
                    'release_date_precision', e.attributes->'release_date_precision',
                    'release_quarter', e.attributes->'release_quarter',
                    'total_rating', e.attributes->'total_rating',
                    'rating_count', e.attributes->'rating_count',
                    'hypes', e.attributes->'hypes',
                    'companies', e.attributes->'companies',
                    'involved_companies', e.attributes->'involved_companies',
                    'franchises', e.attributes->'franchises',
                    'collections', e.attributes->'collections',
                    'steam_app_ids', e.attributes->'steam_app_ids',
                    'parent_game', e.attributes->'parent_game',
                    'version_parent', e.attributes->'version_parent',
                    'source_active', e.attributes->'source_active',
                    'igdb_deleted', e.attributes->'igdb_deleted',
                    'mobile_only', e.attributes->'mobile_only',
                    'adult', e.attributes->'adult',
                    'artwork', e.attributes->'artwork',
                    'backdrop_path', e.attributes->'backdrop_path',
                    'cover', e.attributes->'cover'
                ));
            END IF;

            INSERT INTO catalogue_title_search (
                entity_id, kind, name, name_lower, orig_name, orig_lower, aliases_text,
                image_url, tmdb_id, tvdb_id, igdb_id, rank_weight, hypes, vote_count,
                vote_average, release_date, runtime, game_class, adult, source_active,
                igdb_deleted, mobile_only, has_version_parent, platform_ids, genre_ids, card
            ) VALUES (
                e.id, e.kind, e.name, lower(e.name), v_orig, lower(v_orig), v_aliases,
                e.image_url, v_tmdb, v_tvdb, v_igdb, v_rank, v_hypes, v_votes,
                v_avg, v_rel, v_rt,
                COALESCE(e.attributes->>'game_class', CASE WHEN e.kind = 'game' THEN 'game' ELSE NULL END),
                CASE WHEN jsonb_typeof(e.attributes->'adult') = 'boolean' THEN (e.attributes->>'adult')::boolean ELSE false END,
                CASE WHEN jsonb_typeof(e.attributes->'source_active') = 'boolean' THEN (e.attributes->>'source_active')::boolean ELSE true END,
                CASE WHEN jsonb_typeof(e.attributes->'igdb_deleted') = 'boolean' THEN (e.attributes->>'igdb_deleted')::boolean ELSE false END,
                CASE WHEN jsonb_typeof(e.attributes->'mobile_only') = 'boolean' THEN (e.attributes->>'mobile_only')::boolean ELSE false END,
                (e.attributes ? 'version_parent' AND e.attributes->>'version_parent' IS NOT NULL),
                v_plats, v_genres, v_card
            )
            ON CONFLICT (entity_id) DO UPDATE SET
                kind = EXCLUDED.kind,
                name = EXCLUDED.name,
                name_lower = EXCLUDED.name_lower,
                orig_name = EXCLUDED.orig_name,
                orig_lower = EXCLUDED.orig_lower,
                aliases_text = EXCLUDED.aliases_text,
                image_url = EXCLUDED.image_url,
                tmdb_id = EXCLUDED.tmdb_id,
                tvdb_id = EXCLUDED.tvdb_id,
                igdb_id = EXCLUDED.igdb_id,
                rank_weight = EXCLUDED.rank_weight,
                hypes = EXCLUDED.hypes,
                vote_count = EXCLUDED.vote_count,
                vote_average = EXCLUDED.vote_average,
                release_date = EXCLUDED.release_date,
                runtime = EXCLUDED.runtime,
                game_class = EXCLUDED.game_class,
                adult = EXCLUDED.adult,
                source_active = EXCLUDED.source_active,
                igdb_deleted = EXCLUDED.igdb_deleted,
                mobile_only = EXCLUDED.mobile_only,
                has_version_parent = EXCLUDED.has_version_parent,
                platform_ids = EXCLUDED.platform_ids,
                genre_ids = EXCLUDED.genre_ids,
                card = EXCLUDED.card;
        END;
        $$
    """)

    # Statement-level triggers for catalogue_entities and catalogue_identities
    op.execute("""
        CREATE OR REPLACE FUNCTION cts_entity_trigger() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                DELETE FROM catalogue_title_search WHERE entity_id = OLD.id;
                RETURN NULL;
            END IF;
            IF NEW.kind IN ('movie', 'series', 'game') THEN
                PERFORM cts_sync_entity(NEW.id);
            ELSIF TG_OP = 'UPDATE' AND OLD.kind IN ('movie', 'series', 'game') THEN
                DELETE FROM catalogue_title_search WHERE entity_id = NEW.id;
            END IF;
            RETURN NULL;
        END;
        $$
    """)

    op.execute("DROP TRIGGER IF EXISTS trg_cts_entity_sync ON catalogue_entities")
    op.execute("""
        CREATE TRIGGER trg_cts_entity_sync
        AFTER INSERT OR DELETE OR UPDATE OF kind, name, image_url, attributes ON catalogue_entities
        FOR EACH ROW
        EXECUTE FUNCTION cts_entity_trigger()
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION cts_identity_trigger() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            v_eid integer;
            v_ns text;
        BEGIN
            v_eid := CASE WHEN TG_OP = 'DELETE' THEN OLD.entity_id ELSE NEW.entity_id END;
            v_ns := CASE WHEN TG_OP = 'DELETE' THEN OLD.namespace ELSE NEW.namespace END;
            IF v_ns IN ('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series', 'igdb.game') THEN
                PERFORM cts_sync_entity(v_eid);
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.entity_id IS DISTINCT FROM NEW.entity_id
               AND OLD.namespace IN ('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series', 'igdb.game') THEN
                PERFORM cts_sync_entity(OLD.entity_id);
            END IF;
            RETURN NULL;
        END;
        $$
    """)

    op.execute("DROP TRIGGER IF EXISTS trg_cts_identity_sync ON catalogue_identities")
    op.execute("""
        CREATE TRIGGER trg_cts_identity_sync
        AFTER INSERT OR DELETE OR UPDATE OF entity_id, namespace, external_id ON catalogue_identities
        FOR EACH ROW
        EXECUTE FUNCTION cts_identity_trigger()
    """)

    # Fast single-SQL set-based backfill of all movie/series/game rows (~461K rows)
    op.execute("""
        WITH tmdb_ids AS (
            SELECT DISTINCT ON (entity_id, namespace) entity_id, namespace, external_id::bigint AS ext_id
            FROM catalogue_identities
            WHERE namespace IN ('tmdb.movie', 'tmdb.series') AND external_id ~ '^[0-9]{1,10}$'
            ORDER BY entity_id, namespace, id DESC
        ), tvdb_ids AS (
            SELECT DISTINCT ON (entity_id, namespace) entity_id, namespace, external_id::bigint AS ext_id
            FROM catalogue_identities
            WHERE namespace IN ('tvdb.movie', 'tvdb.series') AND external_id ~ '^[0-9]{1,10}$'
            ORDER BY entity_id, namespace, id DESC
        ), igdb_ids AS (
            SELECT DISTINCT ON (ci.entity_id) ci.entity_id, ci.external_id::bigint AS ext_id
            FROM catalogue_identities ci
            JOIN catalogue_entities ce ON ce.id = ci.entity_id AND ce.kind = 'game'
            WHERE ci.namespace = 'igdb.game' AND ci.external_id ~ '^[0-9]{1,10}$'
            ORDER BY ci.entity_id, (ci.external_id = ce.attributes->>'igdb_id') DESC NULLS LAST, ci.id ASC
        )
        INSERT INTO catalogue_title_search (
            entity_id, kind, name, name_lower, orig_name, orig_lower, aliases_text,
            image_url, tmdb_id, tvdb_id, igdb_id, rank_weight, hypes, vote_count,
            vote_average, release_date, runtime, game_class, adult, source_active,
            igdb_deleted, mobile_only, has_version_parent, platform_ids, genre_ids, card
        )
        SELECT
            e.id,
            e.kind,
            e.name,
            lower(e.name),
            CASE WHEN e.kind IN ('movie', 'series')
                 THEN NULLIF(COALESCE(e.attributes->>'original_title', e.attributes->>'original_name'), '')
                 ELSE NULL END,
            CASE WHEN e.kind IN ('movie', 'series')
                 THEN lower(NULLIF(COALESCE(e.attributes->>'original_title', e.attributes->>'original_name'), ''))
                 ELSE NULL END,
            CASE WHEN e.kind IN ('movie', 'series')
                 THEN NULLIF(e.attributes->>'aliases', '')
                 ELSE NULLIF(btrim(COALESCE(e.attributes->>'former_names', '') || ' ' || COALESCE(e.attributes->>'alternative_names', '')), '') END,
            e.image_url,
            tm.ext_id,
            tv.ext_id,
            ig.ext_id,
            CASE WHEN e.kind IN ('movie', 'series') THEN
                CASE WHEN jsonb_typeof(e.attributes->'popularity') = 'number'
                     THEN (e.attributes->>'popularity')::double precision ELSE 0 END
            ELSE
                CASE WHEN (e.attributes->>'rating_count') ~ '^[0-9]+$'
                     THEN (e.attributes->>'rating_count')::double precision ELSE 0 END
            END,
            CASE WHEN e.kind = 'game' AND (e.attributes->>'hypes') ~ '^[0-9]+$'
                 THEN (e.attributes->>'hypes')::integer ELSE 0 END,
            CASE WHEN e.kind IN ('movie', 'series') THEN
                CASE WHEN jsonb_typeof(e.attributes->'vote_count') = 'number'
                     THEN (e.attributes->>'vote_count')::integer ELSE 0 END
            ELSE
                CASE WHEN (e.attributes->>'rating_count') ~ '^[0-9]+$'
                     THEN (e.attributes->>'rating_count')::integer ELSE 0 END
            END,
            CASE WHEN e.kind IN ('movie', 'series') THEN
                CASE WHEN jsonb_typeof(e.attributes->'vote_average') = 'number'
                     THEN (e.attributes->>'vote_average')::double precision ELSE NULL END
            ELSE
                CASE WHEN jsonb_typeof(e.attributes->'total_rating') = 'number'
                     THEN (e.attributes->>'total_rating')::double precision ELSE NULL END
            END,
            CASE WHEN e.kind IN ('movie', 'series')
                 THEN COALESCE(e.attributes->>'release_date', e.attributes->>'first_air_date')
                 ELSE e.attributes->>'release_date' END,
            CASE WHEN e.kind IN ('movie', 'series') AND jsonb_typeof(e.attributes->'runtime') = 'number'
                 THEN (e.attributes->>'runtime')::integer ELSE NULL END,
            COALESCE(e.attributes->>'game_class', CASE WHEN e.kind = 'game' THEN 'game' ELSE NULL END),
            CASE WHEN jsonb_typeof(e.attributes->'adult') = 'boolean' THEN (e.attributes->>'adult')::boolean ELSE false END,
            CASE WHEN jsonb_typeof(e.attributes->'source_active') = 'boolean' THEN (e.attributes->>'source_active')::boolean ELSE true END,
            CASE WHEN jsonb_typeof(e.attributes->'igdb_deleted') = 'boolean' THEN (e.attributes->>'igdb_deleted')::boolean ELSE false END,
            CASE WHEN jsonb_typeof(e.attributes->'mobile_only') = 'boolean' THEN (e.attributes->>'mobile_only')::boolean ELSE false END,
            (e.attributes ? 'version_parent' AND e.attributes->>'version_parent' IS NOT NULL),
            CASE WHEN e.kind = 'game' THEN cts_extract_obj_ids(e.attributes->'platforms') ELSE '{}'::integer[] END,
            CASE WHEN e.kind = 'game' THEN cts_extract_game_genre_ids(e.attributes)
                 WHEN jsonb_typeof(e.attributes->'genre_ids') = 'array' AND jsonb_array_length(e.attributes->'genre_ids') > 0
                 THEN cts_extract_int_array(e.attributes->'genre_ids')
                 ELSE cts_extract_obj_ids(e.attributes->'genres') END,
            CASE WHEN e.kind IN ('movie', 'series') THEN
                jsonb_strip_nulls(jsonb_build_object(
                    'original_title', e.attributes->'original_title',
                    'original_name', e.attributes->'original_name',
                    'aliases', e.attributes->'aliases',
                    'genres', e.attributes->'genres',
                    'genre_ids', e.attributes->'genre_ids',
                    'original_language', e.attributes->'original_language',
                    'origin_country', e.attributes->'origin_country',
                    'origin_countries', e.attributes->'origin_countries',
                    'countries', e.attributes->'countries',
                    'production_countries', e.attributes->'production_countries'
                ))
            ELSE
                jsonb_strip_nulls(jsonb_build_object(
                    'igdb_id', e.attributes->'igdb_id',
                    'igdb_slug', e.attributes->'igdb_slug',
                    'former_names', e.attributes->'former_names',
                    'alternative_names', e.attributes->'alternative_names',
                    'genres', e.attributes->'genres',
                    'genre_filters', e.attributes->'genre_filters',
                    'platforms', e.attributes->'platforms',
                    'game_class', e.attributes->'game_class',
                    'game_type', e.attributes->'game_type',
                    'category', e.attributes->'category',
                    'ports', e.attributes->'ports',
                    'themes', e.attributes->'themes',
                    'erotic', e.attributes->'erotic',
                    'release_date', e.attributes->'release_date',
                    'release_date_precision', e.attributes->'release_date_precision',
                    'release_quarter', e.attributes->'release_quarter',
                    'total_rating', e.attributes->'total_rating',
                    'rating_count', e.attributes->'rating_count',
                    'hypes', e.attributes->'hypes',
                    'companies', e.attributes->'companies',
                    'involved_companies', e.attributes->'involved_companies',
                    'franchises', e.attributes->'franchises',
                    'collections', e.attributes->'collections',
                    'steam_app_ids', e.attributes->'steam_app_ids',
                    'parent_game', e.attributes->'parent_game',
                    'version_parent', e.attributes->'version_parent',
                    'source_active', e.attributes->'source_active',
                    'igdb_deleted', e.attributes->'igdb_deleted',
                    'mobile_only', e.attributes->'mobile_only',
                    'adult', e.attributes->'adult',
                    'artwork', e.attributes->'artwork',
                    'backdrop_path', e.attributes->'backdrop_path',
                    'cover', e.attributes->'cover'
                ))
            END
        FROM catalogue_entities e
        LEFT JOIN tmdb_ids tm ON tm.entity_id = e.id AND tm.namespace = 'tmdb.' || e.kind
        LEFT JOIN tvdb_ids tv ON tv.entity_id = e.id AND tv.namespace = 'tvdb.' || e.kind
        LEFT JOIN igdb_ids ig ON ig.entity_id = e.id AND e.kind = 'game'
        WHERE e.kind IN ('movie', 'series', 'game')
        ON CONFLICT (entity_id) DO NOTHING
    """)

    # Per-kind compact indexes on catalogue_title_search
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_kind_lower ON catalogue_title_search (kind, name_lower)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_screen_orig_lower ON catalogue_title_search (kind, orig_lower) WHERE kind IN ('movie', 'series') AND orig_lower IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_movie_pairs ON catalogue_title_search USING gin (anylist_title_pairs(name)) WHERE kind = 'movie'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_series_pairs ON catalogue_title_search USING gin (anylist_title_pairs(name)) WHERE kind = 'series'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_game_pairs ON catalogue_title_search USING gin (anylist_title_pairs(name)) WHERE kind = 'game'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_game_aliases_pairs ON catalogue_title_search USING gin (anylist_title_pairs(aliases_text)) WHERE kind = 'game' AND aliases_text IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_screen_orig_pairs ON catalogue_title_search USING gin (anylist_title_pairs(orig_name)) WHERE kind IN ('movie', 'series') AND orig_name IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_screen_aliases_pairs ON catalogue_title_search USING gin (anylist_title_pairs(aliases_text)) WHERE kind IN ('movie', 'series') AND aliases_text IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_game_platforms ON catalogue_title_search USING gin (platform_ids) WHERE kind = 'game'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_cts_game_genres ON catalogue_title_search USING gin (genre_ids) WHERE kind = 'game'")

    # ------------------------------------------------------------------
    # 2. Missing operational, queue-poller, activity, unlock & JSONB indexes
    # ------------------------------------------------------------------
    op.execute("DELETE FROM game_work_demand WHERE active_until < (now() AT TIME ZONE 'UTC') - interval '1 day' AND key LIKE 'cache:%'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_game_work_demand_active_until ON game_work_demand (active_until)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_game_provider_turns_served_at ON game_provider_turns (served_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_game_mapper_items_cat_due ON game_mapper_items (category, next_at) WHERE weight > 0")
    op.execute("CREATE INDEX IF NOT EXISTS ix_game_achievement_unlocks_user_work ON game_achievement_unlocks (user_id, work_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_tracking_activity_user_created ON tracking_activity (user_id, created_at DESC, id DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_tracking_activity_created ON tracking_activity (created_at DESC, id DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_game_activity_user_created ON game_activity (user_id, created_at DESC, id DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_game_activity_created ON game_activity (created_at DESC, id DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_sync_jobs_delivery_pending ON sync_jobs (id) WHERE (stats->>'delivery_pending')::boolean IS TRUE")
    op.execute("CREATE INDEX IF NOT EXISTS ix_sync_jobs_followup_requested ON sync_jobs (id) WHERE (stats->>'followup_requested')::boolean IS TRUE")
    op.execute("CREATE INDEX IF NOT EXISTS ix_netflix_import_pull_pending ON netflix_import_sessions (id) WHERE status = 'committed' AND (result->>'pull_pending')::boolean IS TRUE")
    op.execute("CREATE INDEX IF NOT EXISTS ix_tracking_reviews_active_kind ON tracking_reviews (kind, state) WHERE dismissed_at IS NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_tracking_stream_actions_pending ON tracking_stream_actions (id) WHERE state = 'pending'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_tracking_cloud_actions_pending ON tracking_cloud_actions (id) WHERE state = 'pending'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_tracking_watch_intents_pending ON tracking_watch_intents (id) WHERE state = 'pending'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_streaming_library_deliveries_pending ON streaming_library_deliveries (id) WHERE state = 'pending'")
    op.execute('CREATE INDEX IF NOT EXISTS ix_title_credits_cast_gin ON title_credits USING gin ("cast" jsonb_path_ops)')
    op.execute("CREATE INDEX IF NOT EXISTS ix_title_credits_directors_gin ON title_credits USING gin (directors jsonb_path_ops)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_title_credits_writers_gin ON title_credits USING gin (writers jsonb_path_ops)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_title_credits_studios_gin ON title_credits USING gin (studios jsonb_path_ops)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_catalogue_snapshot_leased ON catalogue_metadata_snapshots (provider, kind, lease_until) WHERE lease_until IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_catalogue_credits_imdb_person ON catalogue_credits ((attributes->>'imdb_person_id')) WHERE provider = 'imdb' AND scope = 'person'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_catalogue_credits_imdb_title ON catalogue_credits ((attributes->>'imdb_title_id')) WHERE provider = 'imdb' AND scope = 'person'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_catalogue_credits_igdb_company_conn ON catalogue_credits ((attributes->>'company_connection')) WHERE provider = 'igdb' AND attributes ? 'company_connection'")

    # ------------------------------------------------------------------
    # 3. Fix write-amplification & phantom-wake triggers
    # ------------------------------------------------------------------

    # 3a. Guard game_stats_mark_metadata against NULL/empty works & 0-user updates,
    #     and restrict game_stats_credit_metadata_changed to kind='game' works.
    op.execute("""
        CREATE OR REPLACE FUNCTION game_stats_mark_metadata(works integer[]) RETURNS void
        LANGUAGE plpgsql AS $$
        DECLARE
            affected_users integer[];
        BEGIN
            IF works IS NULL OR cardinality(works) = 0 THEN
                RETURN;
            END IF;
            SELECT ARRAY(
                SELECT DISTINCT user_id FROM game_entries WHERE work_id = ANY(works)
            ) INTO affected_users;
            IF affected_users IS NULL OR cardinality(affected_users) = 0 THEN
                RETURN;
            END IF;
            UPDATE game_stats_state
            SET metadata_source_revision = metadata_source_revision + 1,
                payload = NULL,
                next_due_at = date_trunc('milliseconds', now() AT TIME ZONE 'UTC')
            WHERE user_id = ANY(affected_users);
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION game_stats_credit_metadata_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            works integer[];
        BEGIN
            IF TG_OP = 'INSERT' THEN
                SELECT array_agg(DISTINCT n.work_id) INTO works
                FROM new_rows n
                JOIN catalogue_entities w ON w.id = n.work_id AND w.kind = 'game';
            ELSIF TG_OP = 'DELETE' THEN
                SELECT array_agg(DISTINCT o.work_id) INTO works
                FROM old_rows o
                JOIN catalogue_entities w ON w.id = o.work_id AND w.kind = 'game';
            ELSE
                SELECT array_agg(DISTINCT c.work_id) INTO works
                FROM (
                    SELECT n.work_id FROM new_rows n JOIN old_rows o USING (id)
                    WHERE (n.work_id, n.contributor_id, n.role, n.role_label, n.attributes->>'source_active')
                          IS DISTINCT FROM
                          (o.work_id, o.contributor_id, o.role, o.role_label, o.attributes->>'source_active')
                    UNION
                    SELECT o.work_id FROM old_rows o JOIN new_rows n USING (id)
                    WHERE (n.work_id, n.contributor_id, n.role, n.role_label, n.attributes->>'source_active')
                          IS DISTINCT FROM
                          (o.work_id, o.contributor_id, o.role, o.role_label, o.attributes->>'source_active')
                ) c
                JOIN catalogue_entities w ON w.id = c.work_id AND w.kind = 'game';
            END IF;
            IF works IS NOT NULL THEN
                PERFORM game_stats_mark_metadata(works);
            END IF;
            RETURN NULL;
        END;
        $$
    """)

    # 3b. Guard mt146 pg_notify work wake triggers so 0-row statements NEVER wake workers.
    op.execute("""
        CREATE OR REPLACE FUNCTION notify_anylist_work_wake_nonempty() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM new_rows) THEN
                PERFORM pg_notify('anylist_work_wake', TG_ARGV[0]);
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION notify_game_stats_wake_upd() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM new_rows n
                JOIN old_rows o ON o.user_id = n.user_id
                WHERE (n.next_due_at, n.source_revision, n.metadata_source_revision)
                      IS DISTINCT FROM
                      (o.next_due_at, o.source_revision, o.metadata_source_revision)
            ) THEN
                PERFORM pg_notify('anylist_work_wake', 'game_statistics');
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    for table, topic in (
        ("activity_card_jobs", "activity_cards"),
        ("season_reconcile_jobs", "season_completion"),
        ("contributor_rank_dirty", "contributor_ranks"),
        ("game_stats_state", "game_statistics"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS trg_notify_work_wake_{topic} ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_notify_work_wake_{topic}_ins ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_notify_work_wake_{topic}_upd ON {table}")
        op.execute(f"""
            CREATE TRIGGER trg_notify_work_wake_{topic}_ins
            AFTER INSERT ON {table}
            REFERENCING NEW TABLE AS new_rows
            FOR EACH STATEMENT
            EXECUTE FUNCTION notify_anylist_work_wake_nonempty('{topic}')
        """)
        if table == "game_stats_state":
            op.execute("""
                CREATE TRIGGER trg_notify_work_wake_game_statistics_upd
                AFTER UPDATE ON game_stats_state
                REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
                FOR EACH STATEMENT
                EXECUTE FUNCTION notify_game_stats_wake_upd()
            """)
        else:
            op.execute(f"""
                CREATE TRIGGER trg_notify_work_wake_{topic}_upd
                AFTER UPDATE ON {table}
                REFERENCING NEW TABLE AS new_rows
                FOR EACH STATEMENT
                EXECUTE FUNCTION notify_anylist_work_wake_nonempty('{topic}')
            """)

    # 3c. Scope stats_metadata_changed on catalogue_entities/identities/credits
    #     to screen-relevant rows only so IGDB game syncs stop causing 6M+ updates
    #     and aborting movie/series UserStatsSnapshot builds.
    op.execute("""
        CREATE OR REPLACE FUNCTION stats_screen_entity_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF EXISTS (SELECT 1 FROM new_rows WHERE kind IN ('movie', 'series', 'person', 'organization')) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            ELSIF TG_OP = 'DELETE' THEN
                IF EXISTS (SELECT 1 FROM old_rows WHERE kind IN ('movie', 'series', 'person', 'organization')) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            ELSE
                IF EXISTS (
                    SELECT 1 FROM new_rows n JOIN old_rows o USING (id)
                    WHERE (n.kind IN ('movie', 'series', 'person', 'organization')
                           OR o.kind IN ('movie', 'series', 'person', 'organization'))
                      AND (n.kind, n.name, n.image_url, n.attributes, n.canonical_person_id, n.canonical_company_id)
                          IS DISTINCT FROM
                          (o.kind, o.name, o.image_url, o.attributes, o.canonical_person_id, o.canonical_company_id)
                ) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS stats_metadata_changed ON catalogue_entities")
    for act, ref in (("INSERT", "NEW TABLE AS new_rows"), ("DELETE", "OLD TABLE AS old_rows"), ("UPDATE", "OLD TABLE AS old_rows NEW TABLE AS new_rows")):
        op.execute(f"DROP TRIGGER IF EXISTS stats_metadata_changed_{act.lower()} ON catalogue_entities")
        op.execute(f"""
            CREATE TRIGGER stats_metadata_changed_{act.lower()}
            AFTER {act} ON catalogue_entities
            REFERENCING {ref}
            FOR EACH STATEMENT
            EXECUTE FUNCTION stats_screen_entity_changed()
        """)

    op.execute("""
        CREATE OR REPLACE FUNCTION stats_screen_identity_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF EXISTS (SELECT 1 FROM new_rows WHERE namespace IN ('tmdb.movie','tmdb.series','tmdb.person','tmdb.company','tvdb.movie','tvdb.series','imdb.title','imdb.person')) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            ELSIF TG_OP = 'DELETE' THEN
                IF EXISTS (SELECT 1 FROM old_rows WHERE namespace IN ('tmdb.movie','tmdb.series','tmdb.person','tmdb.company','tvdb.movie','tvdb.series','imdb.title','imdb.person')) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            ELSE
                IF EXISTS (
                    SELECT 1 FROM new_rows
                    WHERE namespace IN ('tmdb.movie','tmdb.series','tmdb.person','tmdb.company','tvdb.movie','tvdb.series','imdb.title','imdb.person')
                    UNION ALL
                    SELECT 1 FROM old_rows
                    WHERE namespace IN ('tmdb.movie','tmdb.series','tmdb.person','tmdb.company','tvdb.movie','tvdb.series','imdb.title','imdb.person')
                ) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS stats_metadata_changed ON catalogue_identities")
    for act, ref in (("INSERT", "NEW TABLE AS new_rows"), ("DELETE", "OLD TABLE AS old_rows"), ("UPDATE", "OLD TABLE AS old_rows NEW TABLE AS new_rows")):
        op.execute(f"DROP TRIGGER IF EXISTS stats_metadata_changed_{act.lower()} ON catalogue_identities")
        op.execute(f"""
            CREATE TRIGGER stats_metadata_changed_{act.lower()}
            AFTER {act} ON catalogue_identities
            REFERENCING {ref}
            FOR EACH STATEMENT
            EXECUTE FUNCTION stats_screen_identity_changed()
        """)

    op.execute("""
        CREATE OR REPLACE FUNCTION stats_screen_credit_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF EXISTS (SELECT 1 FROM new_rows n JOIN catalogue_entities w ON w.id = n.work_id AND w.kind IN ('movie', 'series')) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            ELSIF TG_OP = 'DELETE' THEN
                IF EXISTS (SELECT 1 FROM old_rows o JOIN catalogue_entities w ON w.id = o.work_id AND w.kind IN ('movie', 'series')) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            ELSE
                IF EXISTS (
                    SELECT 1 FROM new_rows n JOIN catalogue_entities w ON w.id = n.work_id AND w.kind IN ('movie', 'series')
                    UNION ALL
                    SELECT 1 FROM old_rows o JOIN catalogue_entities w ON w.id = o.work_id AND w.kind IN ('movie', 'series')
                ) THEN
                    PERFORM stats_bump_metadata_revision();
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS stats_metadata_changed ON catalogue_credits")
    for act, ref in (("INSERT", "NEW TABLE AS new_rows"), ("DELETE", "OLD TABLE AS old_rows"), ("UPDATE", "OLD TABLE AS old_rows NEW TABLE AS new_rows")):
        op.execute(f"DROP TRIGGER IF EXISTS stats_metadata_changed_{act.lower()} ON catalogue_credits")
        op.execute(f"""
            CREATE TRIGGER stats_metadata_changed_{act.lower()}
            AFTER {act} ON catalogue_credits
            REFERENCING {ref}
            FOR EACH STATEMENT
            EXECUTE FUNCTION stats_screen_credit_changed()
        """)

    # 3d. Stop eager INSERT bloat into read_model_source_revisions on cold new
    #     catalogue_entities/media PKs (matching mt150) and restrict mt132
    #     screen_contributor_credits triggers to movie/series works only.
    op.execute("""
        CREATE OR REPLACE FUNCTION read_model_capture_source() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            old_key bigint;
            new_key bigint;
        BEGIN
            IF TG_OP = 'INSERT' AND TG_ARGV[0] IN ('entity', 'media') THEN
                RETURN NULL;
            END IF;
            IF TG_ARGV[0] = 'entity' AND TG_OP = 'UPDATE'
               AND OLD.kind NOT IN ('movie', 'series', 'person', 'organization')
               AND NEW.kind NOT IN ('movie', 'series', 'person', 'organization') THEN
                RETURN NULL;
            END IF;
            IF TG_OP <> 'INSERT' THEN
                IF TG_ARGV[1] = 'media_id' THEN
                    old_key := OLD.media_id;
                ELSE
                    old_key := OLD.id;
                END IF;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                IF TG_ARGV[1] = 'media_id' THEN
                    new_key := NEW.media_id;
                ELSE
                    new_key := NEW.id;
                END IF;
            END IF;
            IF old_key IS NOT NULL AND old_key IS DISTINCT FROM new_key THEN
                PERFORM read_model_bump_source(TG_ARGV[0], old_key, TG_ARGV[2]::boolean);
            END IF;
            IF new_key IS NOT NULL THEN
                PERFORM read_model_bump_source(TG_ARGV[0], new_key, false);
            END IF;
            RETURN NULL;
        END;
        $$
    """)

    for action, changes in (
        ("insert", "SELECT * FROM new_credits"),
        ("delete", "SELECT * FROM old_credits"),
        (
            "update",
            """
            SELECT before.* FROM old_credits before LEFT JOIN new_credits after USING (id)
            WHERE (before.work_id, before.contributor_id, before.role, before.role_label, before.character_label)
              IS DISTINCT FROM (after.work_id, after.contributor_id, after.role, after.role_label, after.character_label)
            UNION ALL
            SELECT after.* FROM new_credits after LEFT JOIN old_credits before USING (id)
            WHERE (before.work_id, before.contributor_id, before.role, before.role_label, before.character_label)
              IS DISTINCT FROM (after.work_id, after.contributor_id, after.role, after.role_label, after.character_label)
            """,
        ),
    ):
        op.execute(f"""
            CREATE OR REPLACE FUNCTION screen_contributor_credits_{action}() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO read_model_source_revisions(scope, source_id, revision)
                SELECT DISTINCT 'screen_contributor', changed.contributor_id, 1
                FROM ({changes}) changed
                JOIN catalogue_entities w ON w.id = changed.work_id AND w.kind IN ('movie', 'series')
                ORDER BY 2
                ON CONFLICT (scope, source_id) DO UPDATE
                  SET revision = read_model_source_revisions.revision + 1;
                RETURN NULL;
            END;
            $$
        """)

    # ------------------------------------------------------------------
    # 4. Compact read_model_source_revisions (prunes ~9.05M unreferenced
    #    rows & reclaims ~1.2 GB of table/index bloat in < 2 seconds).
    # ------------------------------------------------------------------
    op.execute("""
        CREATE TEMP TABLE _live_rmsr_mt162 ON COMMIT DROP AS
        WITH live_keys AS (
            SELECT scope, source_id FROM read_model_document_dependencies
            UNION
            SELECT scope, source_id FROM screen_profile_placement_dependencies
        )
        SELECT r.scope, r.source_id, r.revision, r.deleted
        FROM live_keys k
        JOIN read_model_source_revisions r ON r.scope = k.scope AND r.source_id = k.source_id
    """)
    op.execute("TRUNCATE read_model_source_revisions")
    op.execute("""
        INSERT INTO read_model_source_revisions (scope, source_id, revision, deleted)
        SELECT scope, source_id, revision, deleted FROM _live_rmsr_mt162
        ON CONFLICT (scope, source_id) DO NOTHING
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_cts_identity_sync ON catalogue_identities")
    op.execute("DROP FUNCTION IF EXISTS cts_identity_trigger()")
    op.execute("DROP TRIGGER IF EXISTS trg_cts_entity_sync ON catalogue_entities")
    op.execute("DROP FUNCTION IF EXISTS cts_entity_trigger()")
    op.execute("DROP FUNCTION IF EXISTS cts_sync_entity(integer)")
    op.execute("DROP FUNCTION IF EXISTS cts_extract_game_genre_ids(jsonb)")
    op.execute("DROP FUNCTION IF EXISTS cts_extract_obj_ids(jsonb)")
    op.execute("DROP FUNCTION IF EXISTS cts_extract_int_array(jsonb)")
    op.execute("DROP TABLE IF EXISTS catalogue_title_search")

    for idx in (
        "ix_game_work_demand_active_until",
        "ix_game_provider_turns_served_at",
        "ix_game_mapper_items_cat_due",
        "ix_game_achievement_unlocks_user_work",
        "ix_tracking_activity_user_created",
        "ix_tracking_activity_created",
        "ix_game_activity_user_created",
        "ix_game_activity_created",
        "ix_sync_jobs_delivery_pending",
        "ix_sync_jobs_followup_requested",
        "ix_netflix_import_pull_pending",
        "ix_tracking_reviews_active_kind",
        "ix_tracking_stream_actions_pending",
        "ix_tracking_cloud_actions_pending",
        "ix_tracking_watch_intents_pending",
        "ix_streaming_library_deliveries_pending",
        "ix_title_credits_cast_gin",
        "ix_title_credits_directors_gin",
        "ix_title_credits_writers_gin",
        "ix_title_credits_studios_gin",
        "ix_catalogue_snapshot_leased",
        "ix_catalogue_credits_imdb_person",
        "ix_catalogue_credits_imdb_title",
        "ix_catalogue_credits_igdb_company_conn",
    ):
        op.execute(f"DROP INDEX IF EXISTS {idx}")

    for table, events, topic in (
        ("activity_card_jobs", "INSERT OR UPDATE", "activity_cards"),
        ("season_reconcile_jobs", "INSERT OR UPDATE", "season_completion"),
        ("contributor_rank_dirty", "INSERT OR UPDATE", "contributor_ranks"),
        ("game_stats_state", "INSERT OR UPDATE OF next_due_at, source_revision, metadata_source_revision", "game_statistics"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS trg_notify_work_wake_{topic}_ins ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_notify_work_wake_{topic}_upd ON {table}")
        op.execute(f"""
            CREATE TRIGGER trg_notify_work_wake_{topic}
            AFTER {events} ON {table}
            FOR EACH STATEMENT
            EXECUTE FUNCTION notify_anylist_work_wake('{topic}')
        """)
    op.execute("DROP FUNCTION IF EXISTS notify_anylist_work_wake_nonempty()")
    op.execute("DROP FUNCTION IF EXISTS notify_game_stats_wake_upd()")

    for table in ("catalogue_entities", "catalogue_identities", "catalogue_credits"):
        for act in ("insert", "delete", "update"):
            op.execute(f"DROP TRIGGER IF EXISTS stats_metadata_changed_{act} ON {table}")
        op.execute(f"""
            CREATE TRIGGER stats_metadata_changed
            AFTER INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH STATEMENT
            EXECUTE FUNCTION stats_metadata_changed()
        """)
    op.execute("DROP FUNCTION IF EXISTS stats_screen_entity_changed()")
    op.execute("DROP FUNCTION IF EXISTS stats_screen_identity_changed()")
    op.execute("DROP FUNCTION IF EXISTS stats_screen_credit_changed()")

"""Complete compact search RAM projection: pg_prewarm, quick-search prefix/norm/acronym columns & indexes."""

from alembic import op


revision = "mt165_search_ram_completion"
down_revision = "mt164_rm_ram_notify"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Install pg_prewarm safely (ignore permission errors on restricted test roles).
    op.execute("""
        DO $$
        BEGIN
            CREATE EXTENSION IF NOT EXISTS pg_prewarm;
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END $$;
    """)

    # ------------------------------------------------------------------
    # 1. Normalized leading-article-stripped title & safe acronym helpers
    # ------------------------------------------------------------------
    op.execute(r"""
        CREATE OR REPLACE FUNCTION cts_normalize_title(p_name text) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT regexp_replace(
                btrim(regexp_replace(
                    regexp_replace(lower(COALESCE(p_name, '')), '[''’]', '', 'g'),
                    '[^[:alnum:]]+', ' ', 'g'
                )),
                '^(the|a|an)\s+', ''
            );
        $$
    """)

    op.execute(r"""
        CREATE OR REPLACE FUNCTION cts_acronym_from_tokens(p_tokens text[]) RETURNS text
        LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
        DECLARE
            n integer := COALESCE(array_length(p_tokens, 1), 0);
            i integer;
            tok text;
            num text;
            parts text := '';
            letters integer := 0;
            one_char integer := 0;
            non_num integer := 0;
            has_digit boolean := false;
        BEGIN
            IF n < 2 OR n > 8 THEN
                RETURN NULL;
            END IF;

            -- Use FOREACH so PostgreSQL array slices (e.g. words[2:n] with lower bound 2)
            -- iterate over every element rather than assuming 1-based indices.
            i := 0;
            FOREACH tok IN ARRAY p_tokens LOOP
                i := i + 1;
                num := NULL;
                IF tok ~ '^[0-9]+$' THEN
                    num := ltrim(tok, '0');
                    IF num = '' THEN num := '0'; END IF;
                ELSIF tok IN ('ii','iii','iv','v','vi','vii','viii','ix','x',
                              'xi','xii','xiii','xiv','xv','xvi','xvii','xviii','xix','xx') THEN
                    num := CASE tok
                        WHEN 'ii' THEN '2' WHEN 'iii' THEN '3' WHEN 'iv' THEN '4'
                        WHEN 'v' THEN '5' WHEN 'vi' THEN '6' WHEN 'vii' THEN '7'
                        WHEN 'viii' THEN '8' WHEN 'ix' THEN '9' WHEN 'x' THEN '10'
                        WHEN 'xi' THEN '11' WHEN 'xii' THEN '12' WHEN 'xiii' THEN '13'
                        WHEN 'xiv' THEN '14' WHEN 'xv' THEN '15' WHEN 'xvi' THEN '16'
                        WHEN 'xvii' THEN '17' WHEN 'xviii' THEN '18' WHEN 'xix' THEN '19'
                        WHEN 'xx' THEN '20'
                    END;
                ELSIF tok = 'i' AND i = n AND n >= 3 THEN
                    num := '1';
                END IF;

                IF num IS NOT NULL THEN
                    parts := parts || num;
                    has_digit := true;
                ELSE
                    non_num := non_num + 1;
                    IF length(tok) = 1 AND tok <> 'i' THEN
                        one_char := one_char + 1;
                    END IF;
                    parts := parts || substr(tok, 1, 1);
                    letters := letters + 1;
                END IF;
            END LOOP;

            IF non_num = 0 OR one_char > (non_num / 2) THEN
                RETURN NULL;
            END IF;
            IF (letters >= 3 OR (letters >= 2 AND has_digit)) AND length(parts) <= 10 THEN
                RETURN parts;
            END IF;
            RETURN NULL;
        END;
        $$
    """)

    op.execute(r"""
        CREATE OR REPLACE FUNCTION cts_title_acronyms(
            p_name text,
            p_weight double precision,
            p_votes integer,
            p_hypes integer
        ) RETURNS text[]
        LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
        DECLARE
            segs text[];
            head text;
            tail text;
            seg text;
            cleaned text;
            words text[];
            n integer;
            acr text;
            result text[] := '{}'::text[];
        BEGIN
            IF p_name IS NULL OR btrim(p_name) = '' THEN
                RETURN '{}'::text[];
            END IF;
            -- Only index acronyms for titles with minimal real-world prominence so
            -- zero-vote entries cannot hijack short franchise acronyms.
            IF COALESCE(p_weight, 0) < 1 AND COALESCE(p_votes, 0) < 50 AND COALESCE(p_hypes, 0) < 2 THEN
                RETURN '{}'::text[];
            END IF;

            segs := ARRAY[p_name];
            IF p_name ~ '(\s*:\s*|\s+[-–—]\s+)' THEN
                head := btrim(regexp_replace(p_name, '(\s*:\s*|\s+[-–—]\s+).*$', ''));
                tail := btrim(regexp_replace(p_name, '^.*?(\s*:\s*|\s+[-–—]\s+)', ''));
                IF head <> '' AND head <> p_name THEN
                    segs := array_append(segs, head);
                END IF;
                IF tail <> '' AND tail <> p_name THEN
                    cleaned := btrim(regexp_replace(regexp_replace(lower(tail), '[''’]', '', 'g'), '[^[:alnum:]]+', ' ', 'g'));
                    IF cleaned <> '' THEN
                        words := regexp_split_to_array(cleaned, '\s+');
                        IF array_length(words, 1) BETWEEN 3 AND 6 THEN
                            segs := array_append(segs, tail);
                        END IF;
                    END IF;
                END IF;
            END IF;

            FOREACH seg IN ARRAY segs LOOP
                cleaned := btrim(regexp_replace(regexp_replace(lower(seg), '[''’]', '', 'g'), '[^[:alnum:]]+', ' ', 'g'));
                IF cleaned = '' THEN
                    CONTINUE;
                END IF;
                words := regexp_split_to_array(cleaned, '\s+');
                n := COALESCE(array_length(words, 1), 0);
                IF n < 2 THEN
                    CONTINUE;
                END IF;

                acr := cts_acronym_from_tokens(words);
                IF acr IS NOT NULL AND NOT (acr = ANY(result)) THEN
                    result := array_append(result, acr);
                END IF;

                IF words[1] IN ('the', 'a', 'an') AND n >= 3 THEN
                    acr := cts_acronym_from_tokens(words[2:n]);
                    IF acr IS NOT NULL AND NOT (acr = ANY(result)) THEN
                        result := array_append(result, acr);
                    END IF;
                END IF;

                -- Final Fantasy VII Remake -> ff7 (strip single word trailing a numeral)
                IF n >= 4
                   AND words[n - 1] ~ '^([0-9]+|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii|xiii|xiv|xv|xvi)$'
                   AND words[n] !~ '^([0-9]+|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii|xiii|xiv|xv|xvi)$' THEN
                    acr := cts_acronym_from_tokens(words[1:(n - 1)]);
                    IF acr IS NOT NULL AND NOT (acr = ANY(result)) THEN
                        result := array_append(result, acr);
                    END IF;
                    IF words[1] IN ('the', 'a', 'an') AND (n - 1) >= 3 THEN
                        acr := cts_acronym_from_tokens(words[2:(n - 1)]);
                        IF acr IS NOT NULL AND NOT (acr = ANY(result)) THEN
                            result := array_append(result, acr);
                        END IF;
                    END IF;
                END IF;
            END LOOP;

            RETURN result;
        END;
        $$
    """)

    # ------------------------------------------------------------------
    # 2. Extend catalogue_title_search with name_norm, quick_weight, acronyms
    # ------------------------------------------------------------------
    op.execute("ALTER TABLE catalogue_title_search ADD COLUMN IF NOT EXISTS name_norm text NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE catalogue_title_search ADD COLUMN IF NOT EXISTS quick_weight double precision NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE catalogue_title_search ADD COLUMN IF NOT EXISTS acronyms text[] NOT NULL DEFAULT '{}'::text[]")

    op.execute("""
        UPDATE catalogue_title_search
        SET name_norm = cts_normalize_title(name),
            quick_weight = CASE
                WHEN kind = 'game' THEN GREATEST(rank_weight, hypes::double precision * 2.0)
                ELSE rank_weight
            END,
            acronyms = cts_title_acronyms(
                name,
                CASE WHEN kind = 'game' THEN GREATEST(rank_weight, hypes::double precision * 2.0) ELSE rank_weight END,
                vote_count,
                hypes
            )
    """)

    # Update cts_sync_entity so triggers keep name_norm, quick_weight, and acronyms in sync.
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
            v_quick double precision;
            v_hypes integer;
            v_votes integer;
            v_avg double precision;
            v_rel text;
            v_rt integer;
            v_plats integer[];
            v_genres integer[];
            v_card jsonb;
            v_norm text;
            v_acronyms text[];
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
                v_quick := v_rank;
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
                v_quick := GREATEST(v_rank, v_hypes::double precision * 2.0);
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

            v_norm := cts_normalize_title(e.name);
            v_acronyms := cts_title_acronyms(e.name, v_quick, v_votes, v_hypes);

            INSERT INTO catalogue_title_search (
                entity_id, kind, name, name_lower, name_norm, orig_name, orig_lower, aliases_text,
                image_url, tmdb_id, tvdb_id, igdb_id, rank_weight, quick_weight, hypes, vote_count,
                vote_average, release_date, runtime, game_class, adult, source_active,
                igdb_deleted, mobile_only, has_version_parent, platform_ids, genre_ids, acronyms, card
            ) VALUES (
                e.id, e.kind, e.name, lower(e.name), v_norm, v_orig, lower(v_orig), v_aliases,
                e.image_url, v_tmdb, v_tvdb, v_igdb, v_rank, v_quick, v_hypes, v_votes,
                v_avg, v_rel, v_rt,
                COALESCE(e.attributes->>'game_class', CASE WHEN e.kind = 'game' THEN 'game' ELSE NULL END),
                CASE WHEN jsonb_typeof(e.attributes->'adult') = 'boolean' THEN (e.attributes->>'adult')::boolean ELSE false END,
                CASE WHEN jsonb_typeof(e.attributes->'source_active') = 'boolean' THEN (e.attributes->>'source_active')::boolean ELSE true END,
                CASE WHEN jsonb_typeof(e.attributes->'igdb_deleted') = 'boolean' THEN (e.attributes->>'igdb_deleted')::boolean ELSE false END,
                CASE WHEN jsonb_typeof(e.attributes->'mobile_only') = 'boolean' THEN (e.attributes->>'mobile_only')::boolean ELSE false END,
                (e.attributes ? 'version_parent' AND e.attributes->>'version_parent' IS NOT NULL),
                v_plats, v_genres, v_acronyms, v_card
            )
            ON CONFLICT (entity_id) DO UPDATE SET
                kind = EXCLUDED.kind,
                name = EXCLUDED.name,
                name_lower = EXCLUDED.name_lower,
                name_norm = EXCLUDED.name_norm,
                orig_name = EXCLUDED.orig_name,
                orig_lower = EXCLUDED.orig_lower,
                aliases_text = EXCLUDED.aliases_text,
                image_url = EXCLUDED.image_url,
                tmdb_id = EXCLUDED.tmdb_id,
                tvdb_id = EXCLUDED.tvdb_id,
                igdb_id = EXCLUDED.igdb_id,
                rank_weight = EXCLUDED.rank_weight,
                quick_weight = EXCLUDED.quick_weight,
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
                acronyms = EXCLUDED.acronyms,
                card = EXCLUDED.card;
        END;
        $$
    """)

    # ------------------------------------------------------------------
    # 3. Compact prefix, normalized-prefix, and acronym indexes on CTS
    # ------------------------------------------------------------------
    for size in (2, 3, 4):
        op.execute(f"""
            CREATE INDEX IF NOT EXISTS ix_cts_quick_{size}
            ON catalogue_title_search (kind, left(name_lower, {size}), quick_weight DESC, entity_id)
        """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_cts_quick_norm_3
        ON catalogue_title_search (kind, left(name_norm, 3), quick_weight DESC, entity_id)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_cts_name_lower_pattern
        ON catalogue_title_search (kind, name_lower text_pattern_ops)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_cts_name_norm_pattern
        ON catalogue_title_search (kind, name_norm text_pattern_ops)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_cts_acronyms
        ON catalogue_title_search USING gin (acronyms)
        WHERE cardinality(acronyms) > 0
    """)
    op.execute("ANALYZE catalogue_title_search")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_cts_acronyms")
    op.execute("DROP INDEX IF EXISTS ix_cts_name_norm_pattern")
    op.execute("DROP INDEX IF EXISTS ix_cts_name_lower_pattern")
    op.execute("DROP INDEX IF EXISTS ix_cts_quick_norm_3")
    for size in (4, 3, 2):
        op.execute(f"DROP INDEX IF EXISTS ix_cts_quick_{size}")

    # Restore mt162 cts_sync_entity without the mt165 columns.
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

    op.execute("ALTER TABLE catalogue_title_search DROP COLUMN IF EXISTS acronyms")
    op.execute("ALTER TABLE catalogue_title_search DROP COLUMN IF EXISTS quick_weight")
    op.execute("ALTER TABLE catalogue_title_search DROP COLUMN IF EXISTS name_norm")
    op.execute("DROP FUNCTION IF EXISTS cts_title_acronyms(text, double precision, integer, integer)")
    op.execute("DROP FUNCTION IF EXISTS cts_acronym_from_tokens(text[])")
    op.execute("DROP FUNCTION IF EXISTS cts_normalize_title(text)")

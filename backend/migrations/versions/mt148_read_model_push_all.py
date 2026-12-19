"""Add media.is_anime column/trigger/backfill and push-invalidate placements and contributor careers."""

from alembic import op

revision = "mt148_read_model_push_all"
down_revision = "mt147_read_model_push_invalid"
branch_labels = None
depends_on = None

_ACTIONS = {
    "insert": ("AFTER INSERT", "NEW TABLE AS after_rows"),
    "delete": ("AFTER DELETE", "OLD TABLE AS before_rows"),
    "update": ("AFTER UPDATE", "OLD TABLE AS before_rows NEW TABLE AS after_rows"),
}


def _changed(action: str, columns: tuple[str, ...], *, key_expr: str = "id") -> str:
    if action == "insert":
        return "SELECT * FROM after_rows"
    if action == "delete":
        return "SELECT * FROM before_rows"
    before = ", ".join(f'b."{c}"' for c in columns)
    after = ", ".join(f'a."{c}"' for c in columns)
    pred = f"ROW({before}) IS DISTINCT FROM ROW({after})"
    join_cond = f"b.{key_expr} = a.{key_expr}" if "," not in key_expr else " AND ".join(
        f"b.{k.strip()} = a.{k.strip()}" for k in key_expr.split(",")
    )
    return f"""
        SELECT b.* FROM before_rows b LEFT JOIN after_rows a ON {join_cond} WHERE {pred}
        UNION ALL
        SELECT a.* FROM after_rows a LEFT JOIN before_rows b ON {join_cond} WHERE {pred}
    """


def _install_bump_triggers(table: str, prefix: str, columns: tuple[str, ...], select_sql: str, *, key_expr: str = "id"):
    for action, (event_sql, refs_sql) in _ACTIONS.items():
        fn = f"{prefix}_{action}"
        changed_sql = _changed(action, columns, key_expr=key_expr)
        op.execute(f"""
            CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO read_model_source_revisions (scope, source_id, revision)
                WITH changes AS ({changed_sql})
                SELECT DISTINCT scope, source_id, 1
                FROM ({select_sql}) AS keys
                WHERE source_id IS NOT NULL
                ORDER BY scope, source_id
                ON CONFLICT (scope, source_id) DO UPDATE
                  SET revision = read_model_source_revisions.revision + 1;
                RETURN NULL;
            END;
            $$
        """)
        op.execute(f"DROP TRIGGER IF EXISTS {fn} ON {table}")
        op.execute(f"""
            CREATE TRIGGER {fn}
            {event_sql} ON {table}
            REFERENCING {refs_sql}
            FOR EACH STATEMENT
            EXECUTE FUNCTION {fn}()
        """)


def _drop_bump_triggers(table: str, prefix: str):
    for action in _ACTIONS:
        fn = f"{prefix}_{action}"
        op.execute(f"DROP TRIGGER IF EXISTS {fn} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {fn}()")


def upgrade():
    # 1. Materialized media.is_anime boolean kept in sync on media_type / tmdb_data changes.
    op.execute("ALTER TABLE media ADD COLUMN IF NOT EXISTS is_anime boolean NOT NULL DEFAULT false")
    op.execute("""
        CREATE OR REPLACE FUNCTION media_is_anime(data jsonb) RETURNS boolean
        LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT coalesce(
                jsonb_path_exists(data, '$.genres[*] ? (@ like_regex "^animation$" flag "i" || @.name like_regex "^animation$" flag "i")')
                AND (
                    data ->> 'original_language' = 'ja'
                    OR jsonb_path_exists(data, '$.origin_country[*] ? (@ like_regex "^jp$" flag "i")')
                    OR jsonb_path_exists(data, '$.production_countries[*].iso_3166_1 ? (@ like_regex "^jp$" flag "i")')
                ),
                false
            );
        $$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION media_sync_is_anime() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.is_anime := (
                NEW.media_type IN ('movie', 'series')
                AND NEW.tmdb_data IS NOT NULL
                AND media_is_anime(NEW.tmdb_data)
            );
            RETURN NEW;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_media_sync_is_anime ON media")
    op.execute("""
        CREATE TRIGGER trg_media_sync_is_anime
        BEFORE INSERT OR UPDATE OF media_type, tmdb_data ON media
        FOR EACH ROW
        EXECUTE FUNCTION media_sync_is_anime()
    """)
    op.execute("""
        UPDATE media
        SET is_anime = media_is_anime(tmdb_data)
        WHERE media_type IN ('movie', 'series')
          AND tmdb_data IS NOT NULL
          AND is_anime IS DISTINCT FROM media_is_anime(tmdb_data)
    """)

    # 2. Push invalidation for screen_profile_placements (when installed).
    op.execute("""
        DO $$
        BEGIN
            IF to_regclass('screen_profile_placements') IS NOT NULL THEN
                ALTER TABLE screen_profile_placements
                    ADD COLUMN IF NOT EXISTS stale boolean NOT NULL DEFAULT false,
                    ADD COLUMN IF NOT EXISTS deleted boolean NOT NULL DEFAULT false;

                CREATE TABLE IF NOT EXISTS screen_profile_placement_dependencies (
                    scope text NOT NULL,
                    source_id bigint NOT NULL,
                    user_id integer NOT NULL,
                    media_id integer NOT NULL,
                    PRIMARY KEY (scope, source_id, user_id, media_id),
                    FOREIGN KEY (user_id, media_id)
                        REFERENCES screen_profile_placements (user_id, media_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS ix_screen_placement_deps_owner
                ON screen_profile_placement_dependencies (user_id, media_id);

                INSERT INTO screen_profile_placement_dependencies (scope, source_id, user_id, media_id)
                SELECT DISTINCT dep.scope, dep.source_id, p.user_id, p.media_id
                FROM screen_profile_placements p
                CROSS JOIN LATERAL jsonb_to_recordset(p.dependencies) AS dep(scope text, source_id bigint, revision bigint)
                ON CONFLICT DO NOTHING;

                UPDATE screen_profile_placements p
                SET stale = coalesce(v.stale, false),
                    deleted = coalesce(v.deleted, false)
                FROM (
                    SELECT pl.user_id, pl.media_id,
                           bool_or(coalesce(src.revision, 0) <> dep.revision) AS stale,
                           bool_or(coalesce(src.deleted, false)) AS deleted
                    FROM screen_profile_placements pl
                    CROSS JOIN LATERAL jsonb_to_recordset(pl.dependencies) AS dep(scope text, source_id bigint, revision bigint)
                    LEFT JOIN read_model_source_revisions src USING (scope, source_id)
                    GROUP BY pl.user_id, pl.media_id
                ) v
                WHERE p.user_id = v.user_id AND p.media_id = v.media_id;

                CREATE OR REPLACE FUNCTION screen_placement_invalidate()
                RETURNS trigger LANGUAGE plpgsql AS $fn$
                BEGIN
                    UPDATE screen_profile_placements AS p
                    SET stale = true,
                        deleted = p.deleted OR changed.deleted
                    FROM (
                        SELECT dep.user_id, dep.media_id, bool_or(b.deleted) AS deleted
                        FROM bumped b
                        JOIN screen_profile_placement_dependencies dep
                          ON dep.scope = b.scope AND dep.source_id = b.source_id
                        WHERE b.revision > 0 OR b.deleted
                        GROUP BY dep.user_id, dep.media_id
                    ) AS changed
                    WHERE p.user_id = changed.user_id
                      AND p.media_id = changed.media_id
                      AND (NOT p.stale OR (changed.deleted AND NOT p.deleted));
                    RETURN NULL;
                END;
                $fn$;

                DROP TRIGGER IF EXISTS trg_screen_placement_invalidate_insert ON read_model_source_revisions;
                CREATE TRIGGER trg_screen_placement_invalidate_insert
                AFTER INSERT ON read_model_source_revisions
                REFERENCING NEW TABLE AS bumped
                FOR EACH STATEMENT
                EXECUTE FUNCTION screen_placement_invalidate();

                DROP TRIGGER IF EXISTS trg_screen_placement_invalidate_update ON read_model_source_revisions;
                CREATE TRIGGER trg_screen_placement_invalidate_update
                AFTER UPDATE ON read_model_source_revisions
                REFERENCING NEW TABLE AS bumped
                FOR EACH STATEMENT
                EXECUTE FUNCTION screen_placement_invalidate();
            END IF;
        END $$;
    """)

    # 3. Push-invalidation source triggers for contributor_career (screen_contributor / screen_studio).
    _install_bump_triggers(
        "catalogue_identities",
        "career_identities",
        ("entity_id", "namespace", "external_id"),
        """
        SELECT 'career_entity_identities'::text AS scope, c.entity_id::bigint AS source_id
        FROM changes c
        WHERE c.namespace IN ('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series')
        UNION
        SELECT 'career_title_id_' || replace(c.namespace, '.', '_') AS scope, c.external_id::bigint AS source_id
        FROM changes c
        WHERE c.namespace IN ('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series', 'tmdb.company')
          AND c.external_id ~ '^[1-9][0-9]{0,9}$'
        """,
    )

    _install_bump_triggers(
        "catalogue_legacy_links",
        "career_legacy_links",
        ("entity_id", "media_id"),
        """
        SELECT 'entity_link'::text AS scope, c.entity_id::bigint AS source_id
        FROM changes c
        """,
        key_expr="media_id",
    )

    _install_bump_triggers(
        "media",
        "career_media",
        ("media_type", "tmdb_id", "tvdb_id", "tmdb_data"),
        """
        SELECT 'career_media_tmdb_' || c.media_type::text AS scope, c.tmdb_id::bigint AS source_id
        FROM changes c
        WHERE c.media_type IN ('movie', 'series') AND c.tmdb_id IS NOT NULL
        UNION
        SELECT 'career_media_tvdb_' || c.media_type::text AS scope, c.tvdb_id::bigint AS source_id
        FROM changes c
        WHERE c.media_type IN ('movie', 'series') AND c.tvdb_id IS NOT NULL
        UNION
        SELECT 'career_person_media'::text AS scope, c.tmdb_id::bigint AS source_id
        FROM changes c
        WHERE c.media_type = 'person' AND c.tmdb_id IS NOT NULL
        UNION
        SELECT 'career_legacy_person'::text AS scope, (el ->> 'id')::bigint AS source_id
        FROM changes c
        CROSS JOIN LATERAL jsonb_array_elements(c.tmdb_data -> 'created_by') AS el
        WHERE c.media_type IN ('movie', 'series')
          AND jsonb_typeof(c.tmdb_data -> 'created_by') = 'array'
          AND (el ->> 'id') ~ '^[1-9][0-9]{0,9}$'
        UNION
        SELECT 'career_legacy_studio'::text AS scope, (el ->> 'id')::bigint AS source_id
        FROM changes c
        CROSS JOIN LATERAL jsonb_array_elements(c.tmdb_data -> 'production_companies') AS el
        WHERE c.media_type IN ('movie', 'series')
          AND jsonb_typeof(c.tmdb_data -> 'production_companies') = 'array'
          AND (el ->> 'id') ~ '^[1-9][0-9]{0,9}$'
        """,
    )

    _install_bump_triggers(
        "title_credits",
        "career_title_credits",
        ("media_type", "tmdb_id", "cast", "directors", "writers", "studios"),
        """
        SELECT 'career_legacy_person'::text AS scope, (el ->> 'id')::bigint AS source_id
        FROM changes c
        CROSS JOIN LATERAL (
            SELECT value AS el FROM jsonb_array_elements(CASE WHEN jsonb_typeof(c."cast") = 'array' THEN c."cast" ELSE '[]'::jsonb END)
            UNION ALL
            SELECT value AS el FROM jsonb_array_elements(CASE WHEN jsonb_typeof(c.directors) = 'array' THEN c.directors ELSE '[]'::jsonb END)
            UNION ALL
            SELECT value AS el FROM jsonb_array_elements(CASE WHEN jsonb_typeof(c.writers) = 'array' THEN c.writers ELSE '[]'::jsonb END)
        ) AS people
        WHERE (el ->> 'id') ~ '^[1-9][0-9]{0,9}$'
        UNION
        SELECT 'career_legacy_studio'::text AS scope, (el ->> 'id')::bigint AS source_id
        FROM changes c
        CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(c.studios) = 'array' THEN c.studios ELSE '[]'::jsonb END) AS el
        WHERE (el ->> 'id') ~ '^[1-9][0-9]{0,9}$'
        """,
    )

    _install_bump_triggers(
        "catalogue_metadata_snapshots",
        "career_snapshots",
        ("entity_id", "provider", "kind", "external_id", "payload", "coverage"),
        """
        SELECT 'career_work_snapshot'::text AS scope, c.entity_id::bigint AS source_id
        FROM changes c
        WHERE c.provider IN ('tmdb', 'tvdb')
          AND c.kind IN ('movie', 'series')
          AND c.entity_id IS NOT NULL
        UNION
        SELECT 'career_series_season_rev'::text AS scope, c.external_id::bigint AS source_id
        FROM changes c
        WHERE c.provider = 'tmdb'
          AND c.kind = 'season_archive_revision'
          AND c.external_id ~ '^[1-9][0-9]{0,9}$'
        """,
    )

    _install_bump_triggers(
        "catalogue_contributor_evidence",
        "career_evidence",
        ("payload",),
        """
        SELECT 'career_evidence_' || c.kind::text AS scope, c.native_id::bigint AS source_id
        FROM changes c
        WHERE c.kind IN ('person', 'studio')
        """,
        key_expr="kind, native_id, variant",
    )

    _install_bump_triggers(
        "screen_actor_appearances",
        "career_appearances",
        ("person_id", "series_id", "projection"),
        """
        SELECT 'career_appearances'::text AS scope, c.person_id::bigint AS source_id
        FROM changes c
        """,
    )

    # Mark existing contributor career docs stale so they rebuild once with full push dependencies.
    op.execute("""
        UPDATE read_model_documents
        SET stale = true
        WHERE namespace IN ('screen_contributor', 'screen_studio')
          AND NOT stale
    """)


def downgrade():
    _drop_bump_triggers("screen_actor_appearances", "career_appearances")
    _drop_bump_triggers("catalogue_contributor_evidence", "career_evidence")
    _drop_bump_triggers("catalogue_metadata_snapshots", "career_snapshots")
    _drop_bump_triggers("title_credits", "career_title_credits")
    _drop_bump_triggers("media", "career_media")
    _drop_bump_triggers("catalogue_legacy_links", "career_legacy_links")
    _drop_bump_triggers("catalogue_identities", "career_identities")

    op.execute("DROP TRIGGER IF EXISTS trg_screen_placement_invalidate_update ON read_model_source_revisions")
    op.execute("DROP TRIGGER IF EXISTS trg_screen_placement_invalidate_insert ON read_model_source_revisions")
    op.execute("DROP FUNCTION IF EXISTS screen_placement_invalidate()")
    op.execute("DROP TABLE IF EXISTS screen_profile_placement_dependencies")
    op.execute("""
        DO $$
        BEGIN
            IF to_regclass('screen_profile_placements') IS NOT NULL THEN
                ALTER TABLE screen_profile_placements
                    DROP COLUMN IF EXISTS deleted,
                    DROP COLUMN IF EXISTS stale;
            END IF;
        END $$;
    """)

    op.execute("DROP TRIGGER IF EXISTS trg_media_sync_is_anime ON media")
    op.execute("DROP FUNCTION IF EXISTS media_sync_is_anime()")
    op.execute("DROP FUNCTION IF EXISTS media_is_anime(jsonb)")
    op.execute("ALTER TABLE media DROP COLUMN IF EXISTS is_anime")

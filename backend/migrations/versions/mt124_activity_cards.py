"""Capture activity changes and store a shared, indexed card projection."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes


revision = 'mt124_activity_cards'
down_revision = 'mt123_notification_failed_jobs'
branch_labels = depends_on = None

_SOURCES = {'tracking_activity': ('screen', 'media_id'), 'game_activity': ('game', 'work_id')}


def upgrade():
    op.execute("""
        CREATE TABLE activity_cards (
            card_id text COLLATE "C" PRIMARY KEY,
            author_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind text NOT NULL CHECK (kind IN ('movie', 'series', 'game')),
            subject_id integer NOT NULL,
            source_group text NOT NULL,
            sort_at timestamp without time zone NOT NULL,
            status varchar(16) NOT NULL,
            score double precision,
            payload jsonb NOT NULL
        )
    """)
    op.execute('CREATE INDEX ix_activity_cards_author_time ON activity_cards (author_id, sort_at DESC, card_id DESC)')
    op.execute('CREATE INDEX ix_activity_cards_title_time ON activity_cards (kind, subject_id, sort_at DESC, card_id DESC)')
    op.execute('CREATE INDEX ix_activity_cards_time ON activity_cards (sort_at DESC, card_id DESC)')
    op.execute('CREATE INDEX ix_activity_cards_group ON activity_cards (author_id, subject_id, source_group, kind)')

    op.execute('CREATE SEQUENCE activity_card_job_revision')
    op.execute("""
        CREATE TABLE activity_card_jobs (
            domain text NOT NULL CHECK (domain IN ('screen', 'game')),
            author_id integer NOT NULL,
            subject_id integer NOT NULL,
            source_group text NOT NULL,
            revision bigint NOT NULL DEFAULT nextval('activity_card_job_revision'),
            due_on date,
            retry_at timestamp with time zone,
            PRIMARY KEY (domain, author_id, subject_id, source_group)
        )
    """)
    op.execute('ALTER SEQUENCE activity_card_job_revision OWNED BY activity_card_jobs.revision')
    op.execute('CREATE INDEX ix_activity_card_jobs_due ON activity_card_jobs (due_on NULLS FIRST, revision)')
    op.execute("""
        CREATE TABLE activity_card_backfill (
            domain text PRIMARY KEY CHECK (domain IN ('screen', 'game')),
            stop_id integer NOT NULL,
            scanned_id integer NOT NULL DEFAULT 0
        )
    """)

    op.execute("""
        CREATE FUNCTION activity_screen_group(payload jsonb, created_at timestamp) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT COALESCE('bulk:' || NULLIF(payload ->> 'watch_batch', ''),
                'window:' || COALESCE(NULLIF(payload ->> 'window_key', ''),
                    NULLIF(payload ->> 'window_started_at', ''), to_char(created_at, 'YYYY-MM-DD')))
        $$
    """)
    op.execute("""
        CREATE FUNCTION activity_game_group(payload jsonb, row_id integer) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT CASE WHEN payload ? 'window_started_at'
                THEN 'window:' || COALESCE(payload ->> 'window_started_at', 'None')
                ELSE 'row:' || row_id::text END
        $$
    """)
    op.execute("""
        CREATE FUNCTION activity_release_days(data jsonb) RETURNS jsonb
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT COALESCE(jsonb_agg(jsonb_build_array(season ->> 'season_number', season ->> 'air_date')
                ORDER BY season ->> 'season_number', season ->> 'air_date'), '[]'::jsonb)
            FROM jsonb_array_elements(CASE WHEN jsonb_typeof(data -> 'seasons') = 'array'
                THEN data -> 'seasons' ELSE '[]'::jsonb END) AS season
            WHERE season ->> 'air_date' IS NOT NULL
        $$
    """)
    for table, (domain, subject) in _SOURCES.items():
        group = f'activity_{domain}_group(payload, {"created_at" if domain == "screen" else "id"})'
        op.execute(f'CREATE INDEX ix_{table}_card_group ON {table} (user_id, {subject}, ({group}))')
        for action, transition in _EVENTS.items():
            name = f'capture_{domain}_activity_{action.lower()}'
            changes = _changes(f'id, user_id, {subject}, created_at, status, score, payload', '', action)
            op.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group)
                    SELECT '{domain}', user_id, {subject}, {group}
                    FROM ({changes}) changes
                    GROUP BY user_id, {subject}, {group}
                    ORDER BY user_id, {subject}, {group}
                    ON CONFLICT (domain, author_id, subject_id, source_group)
                    DO UPDATE SET revision = EXCLUDED.revision, due_on = NULL, retry_at = NULL;
                    RETURN NULL;
                END;
                $$
            """)
            op.execute(f"""
                CREATE TRIGGER {name} AFTER {action} ON {table} REFERENCING {transition}
                FOR EACH STATEMENT EXECUTE FUNCTION {name}();
            """)
    op.execute("""
        CREATE FUNCTION capture_activity_release_corrections() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group)
            SELECT DISTINCT 'screen', a.user_id, a.media_id, activity_screen_group(a.payload, a.created_at)
            FROM before_rows b JOIN after_rows n USING (id)
            JOIN tracking_activity a ON a.media_id = n.id
            WHERE n.media_type = 'series'
                AND b.tmdb_data -> 'seasons' IS DISTINCT FROM n.tmdb_data -> 'seasons'
                AND activity_release_days(b.tmdb_data) IS DISTINCT FROM activity_release_days(n.tmdb_data)
                AND (a.payload -> 'series_completed' = 'true'::jsonb
                     OR (a.status = 'completed' AND a.payload -> 'status_changed' = 'true'::jsonb))
            ORDER BY a.user_id, a.media_id, activity_screen_group(a.payload, a.created_at)
            ON CONFLICT (domain, author_id, subject_id, source_group)
            DO UPDATE SET revision = EXCLUDED.revision, due_on = NULL, retry_at = NULL;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER capture_activity_release_corrections AFTER UPDATE ON media
        REFERENCING OLD TABLE AS before_rows NEW TABLE AS after_rows
        FOR EACH STATEMENT EXECUTE FUNCTION capture_activity_release_corrections();
    """)


def downgrade():
    op.execute('DROP TRIGGER capture_activity_release_corrections ON media')
    op.execute('DROP FUNCTION capture_activity_release_corrections()')
    op.execute('DROP FUNCTION activity_release_days(jsonb)')
    for table, (domain, _) in _SOURCES.items():
        for action in _EVENTS:
            name = f'capture_{domain}_activity_{action.lower()}'
            op.execute(f'DROP TRIGGER {name} ON {table}')
            op.execute(f'DROP FUNCTION {name}()')
        op.execute(f'DROP INDEX ix_{table}_card_group')
    op.execute('DROP FUNCTION activity_screen_group(jsonb, timestamp)')
    op.execute('DROP FUNCTION activity_game_group(jsonb, integer)')
    op.execute('DROP TABLE activity_card_backfill, activity_card_jobs, activity_cards')

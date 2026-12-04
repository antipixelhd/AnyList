"""Distinguish activity windows that may stay visible while publishing."""

from alembic import op

from migrations.versions.mt114_related_detail_sources import _EVENTS, _changes
from migrations.versions.mt124_activity_cards import _SOURCES


revision = 'mt126_home_activity_receipts'
down_revision = 'mt125_activity_title_sources'
branch_labels = depends_on = None

_HOME_EVENTS = {
    'game': ('status_changed', 'rating_changed', 'hours_changed', 'achievements_changed', 'added_to_list'),
    'screen': ('status_changed', 'rating_changed', 'rating_snapshot', 'season_rating_group', 'started_watching',
               'continued_watching', 'series_completed'),
}


def _capture_sources(*, hide_stale):
    for table, (domain, subject) in _SOURCES.items():
        stamp = 'created_at' if domain == 'screen' else 'id'
        columns = f'id, user_id, {subject}, created_at, status, score, payload'
        for action in _EVENTS:
            name = f'capture_{domain}_activity_{action.lower()}'
            changes = _changes(columns, '', action)
            extra_column = ', hide_stale_on' if hide_stale else ''
            removed_join = ''
            hidden = ", '-infinity'::date" if action == 'DELETE' else ', NULL'
            if hide_stale and action == 'UPDATE':
                before = f'activity_{domain}_group(b.payload, b.{stamp})'
                after = f'activity_{domain}_group(n.payload, n.{stamp})'
                withdrawn = ' OR '.join(f"""(b.payload -> '{flag}' = 'true'::jsonb
                    AND n.payload -> '{flag}' IS DISTINCT FROM 'true'::jsonb)""" for flag in _HOME_EVENTS[domain])
                undo = "" if domain == 'game' else """
                    OR NOT (coalesce(nullif(n.payload -> 'finished_seasons', 'null'), '[]'::jsonb)
                            @> coalesce(nullif(b.payload -> 'finished_seasons', 'null'), '[]'::jsonb))
                    OR EXISTS (
                        SELECT key FROM jsonb_each(CASE WHEN jsonb_typeof(b.payload -> 'season_ratings') = 'object'
                            THEN b.payload -> 'season_ratings' ELSE '{}'::jsonb END)
                        WHERE NOT coalesce((n.payload -> 'season_ratings') ? key, false)
                    )
                    OR (jsonb_typeof(b.payload -> 'episodes_watched') = 'number'
                        AND coalesce(nullif(n.payload -> 'episodes_watched', 'null'), '0'::jsonb)
                            < b.payload -> 'episodes_watched')
                """
                removed_join = f"""
                    LEFT JOIN (
                        SELECT DISTINCT b.user_id, b.{subject}, {before} AS source_group
                        FROM before_rows b LEFT JOIN after_rows n USING (id)
                        WHERE n.id IS NULL
                           OR (n.user_id, n.{subject}, {after}) IS DISTINCT FROM (b.user_id, b.{subject}, {before})
                           OR ({withdrawn})
                           OR (b.payload -> 'status_changed' = 'true'::jsonb
                               AND b.status = 'completed' AND n.status <> 'completed')
                           OR (b.score IS NOT NULL AND n.score IS NULL)
                           {undo}
                    ) removed ON removed.user_id = changes.user_id AND removed.{subject} = changes.{subject}
                        AND removed.source_group = activity_{domain}_group(changes.payload, changes.{stamp})
                """
                hidden = ", CASE WHEN bool_or(removed.user_id IS NOT NULL) THEN '-infinity'::date END"
            extra_select = hidden if hide_stale else ''
            extra_update = """, hide_stale_on = least(activity_card_jobs.hide_stale_on,
                activity_card_jobs.due_on, EXCLUDED.hide_stale_on)""" if hide_stale else ''
            op.execute(f"""
                CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group{extra_column})
                    SELECT '{domain}', changes.user_id, changes.{subject},
                        activity_{domain}_group(changes.payload, changes.{stamp}) AS source_group{extra_select}
                    FROM ({changes}) changes {removed_join}
                    GROUP BY 2, 3, 4
                    ORDER BY 2, 3, 4
                    ON CONFLICT (domain, author_id, subject_id, source_group)
                    DO UPDATE SET revision = EXCLUDED.revision, due_on = NULL, retry_at = NULL{extra_update};
                    RETURN NULL;
                END;
                $$
            """)


def _capture_release(*, hide_stale):
    extra_column = ', hide_stale_on' if hide_stale else ''
    extra_value = ", '-infinity'::date" if hide_stale else ''
    extra_update = ", hide_stale_on = '-infinity'::date" if hide_stale else ''
    op.execute(f"""
        CREATE OR REPLACE FUNCTION capture_activity_release_corrections() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO activity_card_jobs (domain, author_id, subject_id, source_group{extra_column})
            SELECT DISTINCT 'screen', a.user_id, a.media_id, activity_screen_group(a.payload, a.created_at){extra_value}
            FROM before_rows b JOIN after_rows n USING (id)
            JOIN tracking_activity a ON a.media_id = n.id
            WHERE n.media_type = 'series'
                AND b.tmdb_data -> 'seasons' IS DISTINCT FROM n.tmdb_data -> 'seasons'
                AND activity_release_days(b.tmdb_data) IS DISTINCT FROM activity_release_days(n.tmdb_data)
                AND (a.payload -> 'series_completed' = 'true'::jsonb
                     OR (a.status = 'completed' AND a.payload -> 'status_changed' = 'true'::jsonb))
            ORDER BY a.user_id, a.media_id, activity_screen_group(a.payload, a.created_at)
            ON CONFLICT (domain, author_id, subject_id, source_group)
            DO UPDATE SET revision = EXCLUDED.revision, due_on = NULL, retry_at = NULL{extra_update};
            RETURN NULL;
        END;
        $$
    """)


def upgrade():
    # Finish any transaction using the old capture functions before classifying
    # its receipts. Block new source writes until the replacement functions commit.
    op.execute('LOCK TABLE media, tracking_activity, game_activity IN SHARE ROW EXCLUSIVE MODE')
    op.execute('ALTER TABLE activity_card_jobs ADD COLUMN hide_stale_on date')
    op.execute("UPDATE activity_card_jobs SET hide_stale_on = '-infinity'::date WHERE due_on IS NULL")
    _capture_sources(hide_stale=True)
    _capture_release(hide_stale=True)


def downgrade():
    op.execute('LOCK TABLE media, tracking_activity, game_activity IN SHARE ROW EXCLUSIVE MODE')
    _capture_release(hide_stale=False)
    _capture_sources(hide_stale=False)
    op.execute('ALTER TABLE activity_card_jobs DROP COLUMN hide_stale_on')

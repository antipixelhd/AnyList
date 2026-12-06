"""Co-load screen character readiness with the authorized title."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = 'mt131_character_observation'
down_revision = 'mt130_steam_achievement_flags'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('media', sa.Column('screen_character_observation', JSONB(), nullable=True))
    # Carry forward only completed legacy checks whose native binding is still
    # independently visible. Missing or ambiguous evidence can recover on demand.
    op.execute("""
        WITH candidates AS MATERIALIZED (
            SELECT CASE WHEN external_id ~ '^[1-9][0-9]{0,9}$' THEN external_id::bigint END AS media_id,
                   entity_id, expires_at,
                   coverage->'images' AS images, payload->>'native' AS native,
                   payload->'title'->'remoteIds' AS remotes
            FROM catalogue_metadata_snapshots
            WHERE provider = 'tvdb' AND kind = 'character_art' AND coverage->>'version' = '3'
              AND coverage->'pending' = 'false'::jsonb
              AND jsonb_typeof(coverage->'images') = 'number'
              AND error_code IS NULL AND expires_at > timezone('UTC', now())
              AND (lease_until IS NULL OR lease_until <= timezone('UTC', now()))
              AND payload->>'native' IS NOT NULL AND payload->>'native' = payload->'title'->>'id'
        )
        UPDATE media AS m SET screen_character_observation = jsonb_build_object(
            'work', candidate.entity_id, 'media', jsonb_build_array(m.tmdb_id, m.tvdb_id, m.imdb_id),
            'until', candidate.expires_at, 'images', candidate.images
        )
        FROM candidates AS candidate
        JOIN catalogue_legacy_links AS link
          ON link.media_id = candidate.media_id AND link.entity_id = candidate.entity_id
        WHERE m.id = candidate.media_id AND m.media_type IN ('movie', 'series')
          AND EXISTS (
              SELECT 1 FROM catalogue_identities i
              WHERE i.entity_id = link.entity_id AND i.namespace = 'tvdb.' || m.media_type::text
                AND i.external_id = candidate.native
          )
          AND (m.tvdb_id::text = candidate.native OR (m.tvdb_id IS NULL AND NOT EXISTS (
              SELECT 1 FROM catalogue_identities i
              WHERE i.entity_id = link.entity_id AND i.namespace = 'tvdb.' || m.media_type::text
                AND i.external_id <> candidate.native
          )))
          AND NOT EXISTS (
              SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(candidate.remotes) = 'array'
                  THEN candidate.remotes ELSE '[]'::jsonb END) AS remote
              WHERE remote->>'sourceName' = 'IMDB' AND (
                  (m.imdb_id IS NOT NULL AND m.imdb_id <> remote->>'id') OR EXISTS (
                      SELECT 1 FROM catalogue_identities i
                      WHERE i.entity_id = link.entity_id AND i.namespace = 'imdb.title'
                        AND i.external_id <> remote->>'id'
                  )
              )
          )
    """)
    op.execute("""
        CREATE FUNCTION clear_screen_character_observation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' AND OLD.namespace IN ('tvdb.movie', 'tvdb.series', 'imdb.title') THEN
                UPDATE media m SET screen_character_observation = NULL
                FROM catalogue_legacy_links l
                WHERE l.entity_id = OLD.entity_id AND l.media_id = m.id
                  AND m.screen_character_observation IS NOT NULL;
            END IF;
            IF TG_OP <> 'DELETE' AND NEW.namespace IN ('tvdb.movie', 'tvdb.series', 'imdb.title') THEN
                UPDATE media m SET screen_character_observation = NULL
                FROM catalogue_legacy_links l
                WHERE l.entity_id = NEW.entity_id AND l.media_id = m.id
                  AND m.screen_character_observation IS NOT NULL;
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER screen_character_identity_membership AFTER INSERT OR DELETE ON catalogue_identities
        FOR EACH ROW EXECUTE FUNCTION clear_screen_character_observation();
    """)
    op.execute("""
        CREATE TRIGGER screen_character_identity_change
        AFTER UPDATE OF entity_id, namespace, external_id ON catalogue_identities FOR EACH ROW
        WHEN ((OLD.entity_id, OLD.namespace, OLD.external_id) IS DISTINCT FROM
              (NEW.entity_id, NEW.namespace, NEW.external_id))
        EXECUTE FUNCTION clear_screen_character_observation();
    """)


def downgrade():
    op.execute('DROP TRIGGER screen_character_identity_change ON catalogue_identities')
    op.execute('DROP TRIGGER screen_character_identity_membership ON catalogue_identities')
    op.execute('DROP FUNCTION clear_screen_character_observation()')
    op.drop_column('media', 'screen_character_observation')

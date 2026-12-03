-- Run only against the restored disposable stress seed.
BEGIN;

UPDATE user_profiles SET privacy_level = 'public',
    country = CASE WHEN user_id % 3 = 0 THEN 'DE' WHEN user_id % 3 = 1 THEN 'GB' END
WHERE user_id IN (SELECT id FROM users WHERE username LIKE 'stress-%');

-- Two distinct follow directions and an independent favorite with no list entry.
INSERT INTO follows (follower_id, following_id)
SELECT actor.id, target.id FROM users actor
JOIN users target ON target.username = 'stress-' || lpad(((actor.id + 4) % 500)::text, 4, '0')
WHERE actor.username LIKE 'stress-%' AND actor.id <> target.id
ON CONFLICT DO NOTHING;

INSERT INTO media_favorites (user_id, media_id)
SELECT users.id, media.id FROM users CROSS JOIN media
WHERE users.username LIKE 'stress-%' AND media.tmdb_id = 8000000
    AND mod(users.id, 3) <> 0
ON CONFLICT DO NOTHING;

INSERT INTO media_favorites (user_id, media_id)
SELECT users.id, media.id FROM users CROSS JOIN media
WHERE users.username IN ('stress-0001', 'stress-2000')
    AND media.tmdb_id BETWEEN 8001000 AND 8003999
ON CONFLICT DO NOTHING;

INSERT INTO tracked_entries
    (user_id, media_id, status, rating_mode, manual_score, season_scores, progress, favorite, rewatch_count)
SELECT users.id, media.id, 'planning', 'manual', 7.5, '{}', 0, false, 0
FROM users CROSS JOIN media
WHERE users.username IN ('stress-0001', 'stress-2000')
    AND media.tmdb_id BETWEEN 8001000 AND 8003999
ON CONFLICT DO NOTHING;

INSERT INTO media_server_connections
    (user_id, type, name, url, token, sync_collection, sync_watched, sync_ratings, sync_playback)
SELECT id, 'stremio', 'Synthetic Stremio', 'http://127.0.0.1:57642', 'fixture',
    false, false, false, false
FROM users WHERE username LIKE 'stress-%' AND id % 4 = 2;

INSERT INTO streaming_library_intents (user_id, media_id, desired)
SELECT connection.user_id, media.id, media.tmdb_id = 8000000
FROM media_server_connections connection CROSS JOIN media
WHERE connection.type = 'stremio' AND media.tmdb_id IN (8000000, 8000004)
ON CONFLICT DO NOTHING;

COMMIT;
ANALYZE;

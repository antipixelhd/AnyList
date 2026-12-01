-- Synthetic activity fixture. The runner admits only a localhost benchmark DB
-- with a new schema. psql users can set days before loading this file.
CREATE TABLE accounts AS
SELECT id, 'user-' || id AS display_name, id <= 9000 AS public,
       jsonb_build_object('game_categories', ARRAY['planned', 'playing', 'complete']) AS preferences
FROM generate_series(1, 10000) AS id;
ALTER TABLE accounts ADD PRIMARY KEY (id);

CREATE TABLE follows (
    viewer_id integer NOT NULL,
    author_id integer NOT NULL,
    PRIMARY KEY (viewer_id, author_id)
);
-- 40 viewers per group. Sparse viewers still follow 500 accounts, but only
-- ten are currently public. Fully private follow lists model an empty feed.
INSERT INTO follows
SELECT viewer, author
FROM generate_series(1, 160) AS viewer
CROSS JOIN LATERAL (
    SELECT 1 + (viewer * 761 + step * 109) % 9000 AS author
    FROM generate_series(1, CASE WHEN viewer <= 40 THEN 20
                                 WHEN viewer <= 80 THEN 500
                                 WHEN viewer <= 120 THEN 10 ELSE 0 END) AS step
    UNION ALL
    SELECT 9001 + (viewer * 97 + step * 17) % 1000
    FROM generate_series(1, CASE WHEN viewer <= 80 THEN 0
                                 WHEN viewer <= 120 THEN 490 ELSE 500 END) AS step
) AS selected
WHERE viewer <> author;

CREATE TABLE works AS
SELECT id, 'Title ' || id AS title, 'https://art.invalid/' || id AS poster,
       jsonb_build_object('seasons', jsonb_build_array(
           jsonb_build_object('number', 1, 'name', 'Season One', 'notes',
                              md5(id::text) || md5((id + 1)::text) || md5((id + 2)::text))
       ), 'external_data', md5((id + 3)::text) || md5((id + 4)::text) || md5((id + 5)::text)) AS metadata
FROM generate_series(1, 50000) AS id;
ALTER TABLE works ADD PRIMARY KEY (id);

CREATE TABLE media_activity (
    card_id integer NOT NULL,
    author_id integer NOT NULL,
    sort_at timestamp NOT NULL,
    subject_id integer NOT NULL,
    kind smallint NOT NULL,
    score smallint NOT NULL,
    payload jsonb NOT NULL
);
CREATE TABLE game_activity (LIKE media_activity);

-- Each user has one activity per day. Writers and subject choice vary by day.
CREATE UNLOGGED TABLE generated AS
SELECT (day - 1) * 10000 + author AS card_id, author AS author_id,
       TIMESTAMP '2024-01-01' + (day - 1) * INTERVAL '1 day'
           + ((author * 7919 + day * 9973) % 10000) * INTERVAL '8 seconds' AS sort_at,
       1 + ((author * 181 + day * 491) % 50000) AS subject_id,
       (CASE WHEN (author * 7 + day * 13) % 10 < 3 THEN 2
             WHEN (author + day) % 2 = 0 THEN 1 ELSE 0 END)::smallint AS kind,
       ((author + day) % 10 + 1)::smallint AS score,
       jsonb_build_object('eligible', (author * 13 + day * 7) % 23 <> 0,
                          'progress', (author + day) % 35,
                          'evidence', jsonb_build_array(author % 9, day % 10, author % 13, day % 17),
                          'status_changed', (author + day) % 3 = 0,
                          'source', md5(author::text) || md5(day::text)) AS payload
FROM generate_series(1, :days) AS day
CROSS JOIN generate_series(1, 10000) AS author;

INSERT INTO media_activity SELECT * FROM generated WHERE kind < 2;
INSERT INTO game_activity SELECT * FROM generated WHERE kind = 2;
DROP TABLE generated;

CREATE TABLE media_indexed AS TABLE media_activity;
CREATE TABLE game_indexed AS TABLE game_activity;
ALTER TABLE media_activity ADD PRIMARY KEY (card_id);
ALTER TABLE game_activity ADD PRIMARY KEY (card_id);
ALTER TABLE media_indexed ADD PRIMARY KEY (card_id);
ALTER TABLE game_indexed ADD PRIMARY KEY (card_id);
CREATE INDEX ON media_activity (author_id);
CREATE INDEX ON media_activity (subject_id);
CREATE INDEX ON game_activity (author_id);
CREATE INDEX ON game_activity (subject_id);
CREATE INDEX ON media_indexed (author_id, sort_at DESC, card_id DESC);
CREATE INDEX ON media_indexed (sort_at DESC, card_id DESC);
CREATE INDEX ON media_indexed (subject_id);
CREATE INDEX ON game_indexed (author_id, sort_at DESC, card_id DESC);
CREATE INDEX ON game_indexed (sort_at DESC, card_id DESC);
CREATE INDEX ON game_indexed (subject_id);

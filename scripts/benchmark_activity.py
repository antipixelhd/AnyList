"""Compare synthetic Home activity reads and writes on disposable PostgreSQL.

Requires psycopg 3. Set ACTIVITY_BENCHMARK_DSN to an empty localhost database
named activity_benchmark. Example:

    python scripts/benchmark_activity.py --output tmp/activity-benchmark.json

The fixture has 10,000 authors and one row per author per day. The current
query reproduces two independently limited, enriched SQL branches in one
round trip. App auth, real card projection rules and browsers are outside
the measurement. The schema is kept so --reuse can rerun the load tests.
"""

import argparse
import json
import math
import os
import random
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict


PAGE_SIZE = 60
GROUPS = {"small": 1, "dense": 41, "sparse": 81, "empty": 121}
SOURCE = {
    "current": ("media_activity", "game_activity"),
    "indexed_split": ("media_indexed", "game_indexed"),
}
METHODS = (*SOURCE, "split_recent", "shared_time", "shared_author", "shared_recent")


def compact(record):
    return f"""jsonb_build_object('progress', {record}.payload->'progress',
        'status_changed', {record}.payload->'status_changed')"""


SHARED_COLUMNS = f"""r.card_id, r.author_id, r.sort_at, r.subject_id, r.kind,
    r.score, (r.payload->>'eligible')::boolean AS eligible, {compact('r')} AS payload"""


def connect(dsn, schema=None):
    db = psycopg.connect(dsn, autocommit=True)
    if schema:
        db.execute(sql.SQL("SET search_path = {}").format(sql.Identifier(schema)))
    db.execute("SET statement_timeout = '120s'")
    return db


def build_cards(db, days, source_seconds):
    start = time.perf_counter()
    db.execute(f"""
        CREATE TABLE cards AS
        SELECT {SHARED_COLUMNS} FROM media_activity AS r
        UNION ALL
        SELECT {SHARED_COLUMNS} FROM game_activity AS r;
        ALTER TABLE cards ADD PRIMARY KEY (card_id);
        CREATE INDEX cards_author_idx ON cards (author_id, sort_at DESC, card_id DESC);
        CREATE INDEX cards_time_idx ON cards (sort_at DESC, card_id DESC);
        CREATE INDEX cards_subject_idx ON cards (kind, subject_id, sort_at DESC, card_id DESC);
        CREATE TABLE fixture_stats (days integer, source_seconds double precision, card_seconds double precision);
    """)
    card_seconds = time.perf_counter() - start
    db.execute("INSERT INTO fixture_stats VALUES (%s, %s, %s)", (days, source_seconds, card_seconds))
    for table in ("accounts", "follows", "works", "media_activity", "game_activity",
                  "media_indexed", "game_indexed", "cards"):
        db.execute(sql.SQL("VACUUM (ANALYZE) {}").format(sql.Identifier(table)))
    print(f"Built and indexed shared cards in {card_seconds:.1f}s", flush=True)


def seed(db, days):
    fixture = Path(__file__).with_name("benchmark_activity_seed.sql").read_text()
    start = time.perf_counter()
    db.execute(fixture.replace(":days", str(days)))
    source_seconds = time.perf_counter() - start
    print(f"Seeded source and indexed split in {source_seconds:.1f}s", flush=True)
    build_cards(db, days, source_seconds)


def split_query(method, mine=False, title=False):
    using_eligible = method == "indexed_split" and not mine and not title
    if title:
        match = "r.kind = %s AND r.subject_id = %s AND (a.public OR r.author_id = %s)"
    elif mine:
        match = "r.author_id = %s"
    elif using_eligible:
        match = """EXISTS (SELECT 1 FROM eligible)
            AND r.author_id IN (SELECT author_id FROM eligible)"""
    else:
        match = """a.public AND r.author_id IN
            (SELECT author_id FROM follows WHERE viewer_id = %s)"""
    branches = [
        f"""(SELECT r.card_id, r.sort_at, r.author_id, r.kind, r.subject_id, r.score,
             r.payload, a.display_name, w.title, w.poster, w.metadata,
             {"a.preferences" if table.startswith("game") else "NULL AS preferences"}
             FROM {table} AS r
             JOIN accounts AS a ON a.id = r.author_id
             JOIN works AS w ON w.id = r.subject_id
             WHERE {match} AND (r.payload->>'eligible')::boolean
             ORDER BY r.sort_at DESC, r.card_id DESC LIMIT {PAGE_SIZE})"""
        for table in SOURCE[method]
    ]
    return (f"WITH {ELIGIBLE} " if using_eligible else "") + " UNION ALL ".join(branches)


ELIGIBLE = """eligible AS MATERIALIZED (
    SELECT f.author_id FROM follows AS f JOIN accounts AS a ON a.id = f.author_id
    WHERE f.viewer_id = %s AND a.public
)"""


def split_recent_query(adaptive=True):
    tables = SOURCE["indexed_split"]
    prefix = f"WITH {ELIGIBLE},"
    recent = ""
    if adaptive:
        latest = ", ".join(f"(SELECT max(sort_at) FROM {table})" for table in tables)
        prefix += f""" start_at AS (
            SELECT greatest({latest}) - INTERVAL '1 day' *
                (96.0 / greatest((SELECT count(*) FROM eligible), 1))
        ),"""
        recent = "AND r.sort_at >= (SELECT * FROM start_at)"
    branches = " UNION ALL ".join(f"""
        SELECT picked.card_id, picked.sort_at, {domain} AS domain FROM eligible
        CROSS JOIN LATERAL (
            SELECT r.card_id, r.sort_at FROM {table} AS r
            WHERE r.author_id = eligible.author_id AND (r.payload->>'eligible')::boolean {recent}
            ORDER BY r.sort_at DESC, r.card_id DESC LIMIT {PAGE_SIZE}
        ) AS picked""" for domain, table in enumerate(tables))
    enriched = " UNION ALL ".join(f"""
        SELECT r.card_id, r.sort_at, r.author_id, r.kind, r.subject_id, r.score,
            {compact('r')}, a.display_name, w.title, w.poster
        FROM candidates JOIN {table} r USING (card_id)
        JOIN accounts a ON a.id = r.author_id
        JOIN works w ON w.id = r.subject_id
        WHERE candidates.domain = {domain}""" for domain, table in enumerate(tables))
    return f"""{prefix} candidates AS MATERIALIZED (
        SELECT * FROM ({branches}) AS activity
        ORDER BY sort_at DESC, card_id DESC LIMIT {PAGE_SIZE}
    ) {enriched} ORDER BY sort_at DESC, card_id DESC"""


def shared_query(method, mine=False, title=False):
    if title:
        candidates = f"""
            SELECT c.card_id, c.sort_at FROM cards AS c
            JOIN accounts AS a ON a.id = c.author_id
            WHERE c.kind = %s AND c.subject_id = %s AND (a.public OR c.author_id = %s)
                AND c.eligible
            ORDER BY c.sort_at DESC, c.card_id DESC LIMIT {PAGE_SIZE}"""
        prefix = "WITH"
    elif mine:
        candidates = f"""
            SELECT card_id, sort_at FROM cards
            WHERE author_id = %s AND eligible
            ORDER BY sort_at DESC, card_id DESC LIMIT {PAGE_SIZE}"""
        prefix = "WITH"
    elif method == "shared_time":
        prefix = f"WITH {ELIGIBLE},"
        candidates = f"""
            SELECT c.card_id, c.sort_at FROM cards AS c
            WHERE EXISTS (SELECT 1 FROM eligible)
                AND c.eligible AND (SELECT c.author_id IN (SELECT author_id FROM eligible))
            ORDER BY c.sort_at DESC, c.card_id DESC LIMIT {PAGE_SIZE}"""
    else:
        prefix = f"WITH {ELIGIBLE},"
        recent = ""
        if method == "shared_recent":
            # Use roughly 96 candidates at the fixture's rate. A second,
            # unrestricted query runs if the bounded window cannot fill a page.
            prefix += """ start_at AS (
                SELECT max(sort_at) - INTERVAL '1 day' *
                    (96.0 / greatest((SELECT count(*) FROM eligible), 1)) FROM cards
            ),"""
            recent = "AND c.sort_at >= (SELECT * FROM start_at)"
        candidates = f"""
            SELECT per_author.card_id, per_author.sort_at FROM eligible
            CROSS JOIN LATERAL (
                SELECT c.card_id, c.sort_at FROM cards AS c
                WHERE c.author_id = eligible.author_id AND c.eligible {recent}
                ORDER BY c.sort_at DESC, c.card_id DESC LIMIT {PAGE_SIZE}
            ) AS per_author
            ORDER BY per_author.sort_at DESC, per_author.card_id DESC LIMIT {PAGE_SIZE}"""
    return f"""{prefix} candidates AS MATERIALIZED ({candidates})
        SELECT c.card_id, c.sort_at, c.author_id, c.kind, c.subject_id, c.score,
            c.payload, a.display_name, w.title, w.poster
        FROM candidates
        JOIN cards AS c USING (card_id)
        JOIN accounts AS a ON a.id = c.author_id
        JOIN works AS w ON w.id = c.subject_id
        ORDER BY candidates.sort_at DESC, candidates.card_id DESC"""


def read_page(db, method, viewer, scope="following", subject=None):
    mine, title = scope == "mine", scope == "title"
    params = (*subject, viewer) if title else (viewer,)
    if method == "split_recent" and (mine or title):
        method = "indexed_split"
    split = method in SOURCE
    query = (split_recent_query() if method == "split_recent" else
             split_query(method, mine, title) if split else shared_query(method, mine, title))
    if method == "current" or (split and (mine or title)):
        params *= 2
    rows = db.execute(query, params).fetchall()
    calls = 1
    raw_rows = len(rows)
    if method in {"split_recent", "shared_recent"} and not mine and not title and len(rows) < PAGE_SIZE:
        fallback = split_recent_query(adaptive=False) if method == "split_recent" else shared_query("shared_author")
        rows = db.execute(fallback, params).fetchall()
        calls += 1
        raw_rows += len(rows)
    if split:
        rows.sort(key=lambda row: (row[1], row[0]), reverse=True)
        rows = rows[:PAGE_SIZE]
        rows = [(*row[:6], {key: row[6][key] for key in ("progress", "status_changed")}, *row[7:10])
                for row in rows]
    return rows, calls, raw_rows


def verify(db):
    comparisons = 0
    # Check each follow cohort, the owner scope, a selection of titles, and a
    # privacy edit made without rewriting the projection.
    cases = [(viewer, "following", None) for viewer in range(1, 161, 5)]
    cases += [(viewer, "mine", None) for viewer in (1, 45, 99, 9001)]
    subjects = db.execute("""SELECT DISTINCT kind, subject_id FROM cards
        WHERE card_id IN (3659, 6093, 9031, 9983, 12999, 17041)""").fetchall()
    cases += [(1, "title", subject) for subject in subjects]

    def compare(viewer, scope, subject):
        baseline = read_page(db, "current", viewer, scope, subject)[0]
        for method in METHODS[1:]:
            actual = read_page(db, method, viewer, scope, subject)[0]
            if actual != baseline:
                raise AssertionError(f"{method} returned different cards for {(viewer, scope, subject)}")

    for viewer, scope, subject in cases:
        compare(viewer, scope, subject)
        comparisons += 1
    old_card = db.execute("""SELECT c.card_id FROM cards c
        JOIN media_activity r USING (card_id)
        WHERE c.card_id < 10000 AND c.eligible AND c.payload = """ + compact("r") +
        " ORDER BY c.card_id LIMIT 1").fetchone()
    if not old_card:
        raise AssertionError("The projection is missing the oldest media activity")
    author = db.execute("""SELECT f.author_id FROM follows f JOIN accounts a ON a.id = f.author_id
        WHERE f.viewer_id = 41 AND a.public LIMIT 1""").fetchone()[0]
    with db.transaction(force_rollback=True):
        db.execute("UPDATE accounts SET public = false WHERE id = %s", (author,))
        compare(41, "following", None)
        if any(row[2] == author for row in read_page(db, "shared_time", 41)[0]):
            raise AssertionError("Private author leaked into Following")
    with db.transaction(force_rollback=True):
        # A future-dated card by a private author forces the recent window to
        # miss every eligible card. The exact fallback still finds history.
        dropped = db.execute("SELECT card_id, kind FROM cards WHERE author_id = 10000 LIMIT 1").fetchone()
        card_id, kind = dropped
        for table in (SOURCE["current"][kind == 2], SOURCE["indexed_split"][kind == 2], "cards"):
            db.execute(f"UPDATE {table} SET sort_at = TIMESTAMP '2099-01-01' WHERE card_id = %s", (card_id,))
        compare(81, "following", None)
        for method in ("split_recent", "shared_recent"):
            if read_page(db, method, 81)[1] != 2:
                raise AssertionError(f"{method} failed to test its historical fallback")
    print(f"Verified {comparisons} reader cases, oldest history, privacy, and historical fallback", flush=True)
    return comparisons + 2


def sample_plans(db):
    result = {}
    for method in METHODS:
        result[method] = {}
        for group, viewer in GROUPS.items():
            query = (split_recent_query() if method == "split_recent" else
                     split_query(method) if method in SOURCE else shared_query(method))
            params = (viewer, viewer) if method == "current" else (viewer,)
            plan = db.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, params).fetchone()[0][0]
            result[method][group] = plan
    return result


def size(db):
    return dict(db.execute("""SELECT c.relname, pg_total_relation_size(c.oid)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r' AND n.nspname = current_schema()
        ORDER BY c.relname""").fetchall())


def writer_source(method, kind):
    return SOURCE.get(method, SOURCE["current"])[int(kind == 2)]


def update_card(db, method, card_id, kind):
    if method == "split_recent":
        method = "indexed_split"
    table = writer_source(method, kind)
    with db.transaction():
        # Reordering a fixed-window card also maintains the chronological
        # indexes. A microsecond shift keeps this fixture's card order stable.
        db.execute(f"""UPDATE {table} SET score = 1 + score %% 10,
            sort_at = sort_at + INTERVAL '1 microsecond' WHERE card_id = %s""", (card_id,))
        if method not in SOURCE:
            db.execute(f"""UPDATE cards AS c SET score = r.score, sort_at = r.sort_at
                FROM {table} AS r WHERE c.card_id = r.card_id AND r.card_id = %s""", (card_id,))


def insert_cost(db, method, items):
    # Measure committed inserts, then remove only these disposable synthetic
    # trial rows outside the timed interval. Existing history is untouched.
    before = db.execute("SELECT pg_current_wal_insert_lsn()").fetchone()[0]
    start = time.perf_counter()
    samples = []
    for card_id, kind in items:
        tick = time.perf_counter()
        table = writer_source(method, kind)
        new_id = -card_id
        with db.transaction():
            db.execute(f"""INSERT INTO {table}
                SELECT %s, author_id, sort_at + INTERVAL '1 day', subject_id, kind, score, payload
                FROM {table} WHERE card_id = %s""", (new_id, card_id))
            if method not in SOURCE:
                db.execute(f"INSERT INTO cards SELECT {SHARED_COLUMNS} FROM {table} r WHERE card_id = %s",
                           (new_id,))
        samples.append(time.perf_counter() - tick)
    elapsed = time.perf_counter() - start
    wal = db.execute("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), %s)", (before,)).fetchone()[0]
    with db.transaction():
        for table in SOURCE.get(method, SOURCE["current"]):
            db.execute(f"DELETE FROM {table} WHERE card_id < 0")
        if method not in SOURCE:
            db.execute("DELETE FROM cards WHERE card_id < 0")
    return {**latency(samples), "writes": len(samples), "writes_per_s": len(samples) / elapsed,
            "wal_bytes_per_write": int(wal) / len(samples),
            "rows_inserted_per_write": 1 if method in SOURCE else 2}


def latency(samples):
    if not samples:
        return {"p50_ms": None, "p95_ms": None, "p99_ms": None}
    ordered = sorted(samples)
    return {"p50_ms": statistics.median(ordered) * 1000,
            "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1] * 1000,
            "p99_ms": ordered[math.ceil(0.99 * len(ordered)) - 1] * 1000}


def load(dsn, schema, method, clients, seconds, write_rate, write_items, group=None):
    start_at = finished_at = 0.0

    def begin():
        nonlocal start_at, finished_at
        start_at = time.perf_counter()
        finished_at = start_at + seconds

    barrier = threading.Barrier(clients + 1 + bool(write_rate), action=begin)

    def reader(worker):
        random_viewer = random.Random(worker)
        requests = []
        with connect(dsn, schema) as db:
            barrier.wait(timeout=45)
            while time.perf_counter() < finished_at:
                if group:
                    viewer, scope = GROUPS[group] + random_viewer.randrange(40), "following"
                else:
                    # Most requests are Following. Mine is included to reflect
                    # account/profile use in the same workload.
                    selection = random_viewer.random()
                    scope = "mine" if selection < 0.15 else "following"
                    if scope == "mine":
                        viewer = random_viewer.randint(1, 10000)
                    else:
                        cohort = ("small" if selection < 0.55 else "dense" if selection < 0.85
                                  else "sparse" if selection < 0.95 else "empty")
                        viewer = GROUPS[cohort] + random_viewer.randrange(40)
                start = time.perf_counter()
                rows, calls, raw_rows = read_page(db, method, viewer, scope)
                payload_bytes = len(json.dumps(rows, default=str, separators=(",", ":")))
                requests.append((time.perf_counter() - start, calls, raw_rows, payload_bytes))
        return requests

    def writer():
        timings = []
        with connect(dsn, schema) as db:
            barrier.wait(timeout=45)
            for index in range(math.ceil(seconds * write_rate)):
                due = start_at + index / write_rate
                if time.perf_counter() < due:
                    time.sleep(max(0, due - time.perf_counter()))
                if time.perf_counter() >= finished_at:
                    break
                before = time.perf_counter()
                update_card(db, method, *write_items[index % len(write_items)])
                timings.append(time.perf_counter() - before)
        return timings

    with ThreadPoolExecutor(max_workers=clients + 1) as pool:
        readers = [pool.submit(reader, worker) for worker in range(clients)]
        writes = pool.submit(writer) if write_rate else None
        barrier.wait(timeout=45)
        readings = [entry for future in readers for entry in future.result()]
        write_times = writes.result() if writes else []
        elapsed = time.perf_counter() - start_at
    times, calls, rows, payloads = zip(*readings)
    return {"method": method, "clients": clients, "write_rate": write_rate, "group": group,
            "reads": len(times), "reads_per_s": len(times) / elapsed, **latency(times),
            "mean_sql_calls": statistics.mean(calls), "mean_rows_to_runner": statistics.mean(rows),
            "mean_response_bytes": statistics.mean(payloads), "writes": len(write_times),
            "write_target": math.ceil(seconds * write_rate),
            "write_p95_ms": latency(write_times)["p95_ms"], "elapsed_s": elapsed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", default="activity_bench")
    parser.add_argument("--reuse", action="store_true")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--seconds", type=float, default=6)
    parser.add_argument("--clients", type=int, nargs="+", default=[1, 16, 64, 128])
    parser.add_argument("--write-rate", type=int, nargs="+", default=[25])
    parser.add_argument("--stress-clients", type=int, default=64)
    parser.add_argument("--insert-samples", type=int, default=400)
    parser.add_argument("--skip-cohorts", action="store_true")
    parser.add_argument("--mixed-only", action="store_true", help="Run the concurrent read/write trial only")
    parser.add_argument("--methods", nargs="+", choices=METHODS, default=METHODS,
                        help="Measure the selected methods after checking all methods for parity")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    dsn = os.environ.get("ACTIVITY_BENCHMARK_DSN", "")
    target = conninfo_to_dict(dsn)
    if (target.get("host") not in {"127.0.0.1", "localhost", "::1"}
            or target.get("dbname") != "activity_benchmark" or not args.schema.startswith("activity_bench")
            or target.get("service") or target.get("hostaddr")):
        parser.error("Use a localhost activity_benchmark database and an activity_bench schema.")
    if min(args.days, args.seconds, args.stress_clients, args.insert_samples,
           *args.clients, *args.write_rate) <= 0:
        parser.error("Days, duration, clients, write rate and sample counts must be positive.")
    with connect(dsn) as admin:
        if not args.reuse:
            admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(args.schema)))
    with connect(dsn, args.schema) as db:
        if not args.reuse:
            seed(db, args.days)
        days, source_seconds, card_seconds = db.execute("SELECT * FROM fixture_stats").fetchone()
        if args.reuse:
            for table in (*SOURCE["current"], *SOURCE["indexed_split"], "cards"):
                db.execute(f"""WITH restored AS (
                    SELECT card_id, (author_id + %s) %% 10 + 1 AS score,
                        TIMESTAMP '2024-01-01' + (%s - 1) * INTERVAL '1 day'
                        + ((author_id * 7919 + %s * 9973) %% 10000) * INTERVAL '8 seconds' AS sort_at
                    FROM {table} WHERE card_id > %s
                )
                UPDATE {table} AS actual SET score = restored.score, sort_at = restored.sort_at
                FROM restored WHERE actual.card_id = restored.card_id
                    AND (actual.score, actual.sort_at) IS DISTINCT FROM (restored.score, restored.sort_at)""",
                    (days, days, days, (days - 1) * 10000))
        verified = verify(db)
        write_items = db.execute("""SELECT card_id, kind FROM cards
            WHERE card_id > %s ORDER BY md5(card_id::text) LIMIT %s""",
            ((days - 1) * 10000, max(1000, args.insert_samples))).fetchall()
        result = {"postgres": db.execute("SELECT version()").fetchone()[0], "days": days,
                  "authors": 10000, "cards": db.execute("SELECT count(*) FROM cards").fetchone()[0],
                  "source_seed_seconds": source_seconds, "card_build_seconds": card_seconds,
                  "verified_reader_cases": verified, "sizes_bytes": size(db),
                  "plans": {} if args.mixed_only else sample_plans(db),
                  "insert_cost": {}, "loads": []}
        if not args.mixed_only:
            for method in ("current", "indexed_split", "shared_time"):
                result["insert_cost"][method] = insert_cost(db, method, write_items[:args.insert_samples])
        runs = [] if args.mixed_only else [(clients, 0, None) for clients in args.clients]
        runs.extend((args.stress_clients, rate, None) for rate in args.write_rate)
        if not args.skip_cohorts and not args.mixed_only:
            runs += [(args.stress_clients, 0, group) for group in GROUPS if group != "empty"]
        args.output.parent.mkdir(parents=True, exist_ok=True)
        for run_number, (clients, write_rate, group) in enumerate(runs):
            offset = run_number % len(args.methods)
            order = args.methods[offset:] + args.methods[:offset]
            for method in order:
                row = load(dsn, args.schema, method, clients, args.seconds, write_rate, write_items, group)
                result["loads"].append(row)
                print(f"{method:13s} {clients:3} clients, {write_rate:2} writes/s, {group or 'mixed':6s} "
                      f"{row['reads_per_s']:7.1f} reads/s, p95 {row['p95_ms']:.1f}ms", flush=True)
                args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

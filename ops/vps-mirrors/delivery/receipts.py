"""Report only aggregate queue state. No provider data or webhook credential."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

ROOT = Path("/var/lib/anylist-receipt-audit")
INBOX = Path("/var/lib/anylist-igdb-inbox/receipts.db")


def sample(db, previous, now):
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    revision, = db.execute("SELECT revision FROM clock WHERE seq=1").fetchone()
    last = previous.get("revision", 0)
    # A quiet feed is a warning. A decreasing revision is a restore that
    # requires reconciliation, even when the owner has not changed.
    # Recovery observations share the ordering clock, never webhook arrivals.
    latest, = db.execute("SELECT max(revision) FROM arrival").fetchone()
    arrival = latest or 0
    changed = now if arrival > previous.get("arrival", last) else previous.get("last_progress", now)
    data = {"checked": now, "revision": max(last, revision), "arrival": arrival, "last_progress": changed,
            "restored": revision < last, "quiet_seconds": max(0, now - changed)}
    for table in ("work", "source_change"):
        count, oldest = db.execute(f"SELECT count(*),min(first_at) FROM {table}").fetchone()
        data[table] = count
        data[table + "_age"] = max(0, now - oldest // 1000) if oldest else 0
    data["impact"], = db.execute("""SELECT count(*) FROM impact i
        LEFT JOIN impact_receipt r ON r.game=i.game WHERE r.epoch IS NULL OR r.epoch<i.epoch""").fetchone()
    data["impact_holds"], = db.execute("SELECT count(*) FROM impact_hold").fetchone()
    data["impact_timeouts"] = 0
    if db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='impact_timeout'").fetchone():
        data["impact_timeouts"], = db.execute("""SELECT count(*) FROM main.impact_timeout
            JOIN impact USING(game,epoch) WHERE attempts>=3""").fetchone()
    # first_at on impact can predate a later change to the same game.
    # Measure progress by the latest committed acknowledgement instead.
    last_ack, = db.execute("SELECT max(checked) FROM impact_receipt").fetchone()
    started = previous.get("pending_since") if previous.get("impact") else None
    data["pending_since"] = (started or now) if data["impact"] else 0
    data["impact_stalled"] = max(0, now - max(last_ack or 0, data["pending_since"])) if data["impact"] else 0
    return data


if __name__ == "__main__":
    path = ROOT / "status.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    ledger = Path("/var/lib/anylist-impact-beta/subscriber.db")
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("ATTACH ? AS incoming", (INBOX.as_uri() + "?mode=ro",))
        if (db.execute("SELECT database_name FROM main.subscriber").fetchall() != [("anylist_preview_beta",)]
                or db.execute("SELECT count(*) FROM main.sqlite_master WHERE type='table' AND name IN "
                              "('impact_receipt','impact_hold','impact_review_history')").fetchone() != (3,)
                or db.execute("SELECT epoch FROM main.subscriber").fetchone() >
                   db.execute("SELECT epoch FROM incoming.generation").fetchone()):
            raise ValueError("Invalid impact ledger")
        data = sample(db, previous, int(time.time()))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)

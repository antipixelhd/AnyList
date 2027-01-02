"""Bounded local delivery health for the admin snapshot."""
import json
import os
import time
from pathlib import Path
from sqlalchemy import text

from core.mirror.contracts import STREAMS
from core.mirror.feed import manifest

LAG_DEGRADED_SECONDS = 600


async def delivery_health(db):
    streams = os.getenv("MIRROR_STREAMS", "")
    if not streams:
        return None
    status = "healthy"
    details = {}
    try:
        root = Path(os.environ["MIRROR_ROOT"])
        if audit_path := os.getenv("MIRROR_AUDIT"):
            audit = json.loads(Path(audit_path).read_text())
            age = int(time.time()) - audit["checked"]
            details["audit"] = {"checked_seconds_ago": age, "failures": audit["failures"][:16]}
            if receipts := audit.get("receipts"):
                details["receipts"] = receipts
                if receipts["quiet_seconds"] >= 21600 or receipts["impact_holds"]:
                    status = "degraded"
            if audit["failures"] or not -60 <= age <= 900:
                status = "critical"
        for stream in streams.split(","):
            scope = STREAMS.get(stream, "igdb.media" if stream == "index" else None)
            meta = manifest(root / scope, scope)
            info = {"generation": meta["generation"], "bytes": meta["bytes"]}
            details[stream] = info
            if stream == "index":
                path = Path(os.environ["MIRROR_INDEX"])
                receipt = json.loads(path.with_suffix(".json").read_text())
                age = int(time.time()) - receipt["checked"]
                info.update(installed_generation=receipt["generation"], checked_seconds_ago=age)
                if (not path.is_file() or age > 1800 or receipt["generation"] > meta["generation"]
                        or (receipt["generation"] == meta["generation"] and receipt["sha256"] != meta["sha256"])):
                    status = "critical"
                elif status != "critical" and (age > 900 or (receipt["generation"] != meta["generation"] and age > LAG_DEGRADED_SECONDS)):
                    status = "degraded"
                continue
            row = (await db.execute(text("""SELECT cursor, high, generation, checksum,
                extract(epoch FROM now()-checked)::int AS age,
                extract(epoch FROM now()-progressed)::int AS idle,
                (SELECT count(*) FROM mirror_holds WHERE stream=:stream AND
                    NOT (stream='editions' AND reason='waiting_platform')) AS held,
                (SELECT count(*) FROM mirror_holds WHERE stream=:stream AND
                    stream='editions' AND reason='waiting_platform') AS waiting
                FROM mirror_delivery WHERE stream=:stream"""), {"stream": stream})).mappings().one_or_none()
            if not row or row["age"] is None:
                status = "critical"
                continue
            lag = meta["high"] - row["cursor"]
            # Time spent caught up before a new publication isn't a stall.
            # Once the consumer has seen a backlog, later releases must not
            # reset its progress clock.
            idle = row["idle"] if row["high"] > row["cursor"] else row["age"]
            if lag > 0:
                info["lag_idle_seconds"] = idle
            info.update(sequence_lag=lag, holds=row["held"], checked_seconds_ago=row["age"])
            if stream == "editions":
                info["waiting_platform"] = row["waiting"]
            info["installed_generation"] = row["generation"]
            if (row["age"] > 1800 or lag < 0 or row["generation"] > meta["generation"]
                    or (row["generation"] == meta["generation"] and row["checksum"] != meta["sha256"])
                    or (lag and (idle or 0) > 1800)):
                status = "critical"
            elif status != "critical" and (
                row["held"]
                or row["age"] > 900
                or (lag and (idle or 0) > LAG_DEGRADED_SECONDS)
                or (row["generation"] != meta["generation"] and row["age"] > LAG_DEGRADED_SECONDS)
            ):
                status = "degraded"
    except Exception as exc:
        status = "critical"
        details["error"] = type(exc).__name__
    return dict(name="mirror_delivery", status=status, details=details,
                summary="Mirror subscriptions are current" if status == "healthy" else "Mirror delivery needs review")

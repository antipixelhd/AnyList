"""Bounded local delivery health for the admin snapshot."""
import os
from pathlib import Path
from sqlalchemy import text

from core.mirror.contracts import STREAMS
from core.mirror.feed import manifest


async def delivery_health(db):
    streams = os.getenv("MIRROR_STREAMS", "")
    if not streams:
        return None
    status = "healthy"
    details = {}
    try:
        root = Path(os.environ["MIRROR_ROOT"])
        for stream in streams.split(","):
            scope = STREAMS.get(stream, "igdb.media" if stream == "index" else None)
            meta = manifest(root / scope, scope)
            info = {"generation": meta["generation"], "bytes": meta["bytes"]}
            details[stream] = info
            if stream == "index":
                if not Path(os.environ["MIRROR_INDEX"]).is_file():
                    status = "critical"
                continue
            row = (await db.execute(text("""SELECT cursor, generation, checksum,
                extract(epoch FROM now()-checked)::int AS age,
                extract(epoch FROM now()-progressed)::int AS idle,
                (SELECT count(*) FROM mirror_holds WHERE stream=:stream) AS held
                FROM mirror_delivery WHERE stream=:stream"""), {"stream": stream})).mappings().one_or_none()
            if not row or row["age"] is None:
                status = "critical"
                continue
            lag = meta["high"] - row["cursor"]
            info.update(sequence_lag=lag, holds=row["held"], checked_seconds_ago=row["age"])
            if (row["age"] > 1800 or lag < 0 or row["generation"] > meta["generation"]
                    or (row["generation"] == meta["generation"] and row["checksum"] != meta["sha256"])
                    or (lag and (row["idle"] or 0) > 1800)):
                status = "critical"
            elif status != "critical" and (lag or row["held"] or row["age"] > 900):
                status = "degraded"
    except Exception as exc:
        status = "critical"
        details["error"] = type(exc).__name__
    return dict(name="mirror_delivery", status=status, details=details,
                summary="Mirror subscriptions are current" if status == "healthy" else "Mirror delivery needs review")

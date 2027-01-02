import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1:5432/anylist_test")

from core import series_changes
from core.mirror.health import LAG_DEGRADED_SECONDS, delivery_health


class _MappingsResult:
    def __init__(self, row):
        self._row = row

    def mappings(self):
        return self

    def one_or_none(self):
        return self._row


class TvdbPollAndMirrorHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_poll_tvdb_treats_over_24h_lag_as_gap_and_advances_cursor(self):
        now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        cutoff = int(now.timestamp()) - 60
        cursor = SimpleNamespace(payload={"since": cutoff - 5 * 86400, "seen": []})

        db = SimpleNamespace(
            scalar=AsyncMock(return_value=True),
            scalars=AsyncMock(return_value=[]),
        )
        with (
            patch.object(series_changes, "_cursor", AsyncMock(return_value=cursor)),
            patch.object(series_changes, "_enqueue", AsyncMock()),
            patch("core.series_changes.tvdb.episode_update_page", AsyncMock(return_value=([], None, 0))) as fetch,
        ):
            count = await series_changes.poll_tvdb(db, "key", now)

        self.assertEqual(count, 0)
        fetch.assert_awaited_once()
        # Restarted from cutoff - 3600 - overlap instead of 5 days ago
        called_since = fetch.await_args.args[1]
        self.assertEqual(called_since, cutoff - 3600 - series_changes._OVERLAP)
        self.assertEqual(cursor.payload["since"], cutoff)
        self.assertTrue(cursor.payload["recovered_gap"])

    async def test_poll_tvdb_caps_excessive_pages_and_falls_back_to_gap(self):
        now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        cutoff = int(now.timestamp()) - 60
        cursor = SimpleNamespace(payload={"since": cutoff - 7200, "seen": []})

        db = SimpleNamespace(
            scalar=AsyncMock(return_value=True),
            scalars=AsyncMock(return_value=[]),
        )

        async def infinite_pages(_key, _since, page):
            return ([{"timeStamp": cutoff - 10, "recordId": page + 1, "methodInt": 2}], page + 1, 999999)

        with (
            patch.object(series_changes, "_cursor", AsyncMock(return_value=cursor)),
            patch.object(series_changes, "_enqueue", AsyncMock()),
            patch("core.series_changes.tvdb.episode_update_page", AsyncMock(side_effect=infinite_pages)) as fetch,
        ):
            count = await series_changes.poll_tvdb(db, "key", now)

        self.assertEqual(count, 0)
        self.assertEqual(fetch.await_count, series_changes._MAX_TVDB_PAGES)
        self.assertEqual(cursor.payload["since"], cutoff)
        self.assertTrue(cursor.payload["recovered_gap"])

    async def test_mirror_delivery_allows_transient_lag_within_grace_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = {"generation": 2, "bytes": 100, "high": 50, "sha256": "abc"}
            base_row = {
                "cursor": 45,
                "high": 50,
                "generation": 2,
                "checksum": "abc",
                "age": 30,
                "idle": 30,
                "held": 0,
                "reviewing": 0,
                "waiting": 0,
            }
            with (
                patch.dict(os.environ, {"MIRROR_ROOT": str(root), "MIRROR_STREAMS": "gallery", "MIRROR_AUDIT": ""}),
                patch("core.mirror.health.manifest", return_value=meta),
            ):
                # Transient lag (idle=30s <= LAG_DEGRADED_SECONDS) stays healthy
                db_healthy = SimpleNamespace(execute=AsyncMock(return_value=_MappingsResult(base_row)))
                report = await delivery_health(db_healthy)
                self.assertEqual(report["status"], "healthy")

                # Stale lag (idle > LAG_DEGRADED_SECONDS) becomes degraded
                stale_row = {**base_row, "idle": LAG_DEGRADED_SECONDS + 1}
                db_degraded = SimpleNamespace(execute=AsyncMock(return_value=_MappingsResult(stale_row)))
                report = await delivery_health(db_degraded)
                self.assertEqual(report["status"], "degraded")

                for high, expected in ((45, "healthy"), (48, "critical")):
                    row = {**base_row, "high": high, "idle": 7200}
                    db = SimpleNamespace(execute=AsyncMock(return_value=_MappingsResult(row)))
                    self.assertEqual((await delivery_health(db))["status"], expected)


if __name__ == "__main__":
    unittest.main()

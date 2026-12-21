"""Tests for the daily TMDB export negative-lookup gate and global World Premiere bans."""

import gzip
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException

from core import tmdb_daily_export
from core.browse import browse_page
from core.catalog_search import media_is_world_premiere, title_ends_with_world_premiere


def _write_gz_ndjson(path: Path, rows: list[dict]) -> Path:
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    return path


class _FakeScalarsResult:
    def __init__(self, values):
        self._values = list(values)

    def all(self):
        return self._values


class _FakeDB:
    def __init__(self, existing_ids=()):
        self._existing = [str(i) for i in existing_ids]
        self.scalars = AsyncMock(side_effect=self._scalars)
        self.commit = AsyncMock()

    async def _scalars(self, _stmt):
        return _FakeScalarsResult(self._existing)


class TmdbDailyExportTests(unittest.IsolatedAsyncioTestCase):
    def _build_fixture(self, folder: Path, *, observed_at=None) -> Path:
        movies = _write_gz_ndjson(
            folder / "movies.json.gz",
            [
                {"id": 1003596, "original_title": "Avengers: Doomsday", "popularity": 111.4, "adult": False, "video": False},
                {"id": 500001, "original_title": "Quiet Indie Gem", "popularity": 0.4, "adult": False, "video": False},
                {"id": 500002, "original_title": "Amélie: The Lost Reel", "popularity": 0.3, "adult": False, "video": False},
                {"id": 500003, "original_title": "Blocked Adult Film", "popularity": 50.0, "adult": True, "video": False},
                {"id": 500004, "original_title": "Blocked Video Compilation", "popularity": 50.0, "adult": False, "video": True},
                {"id": 500005, "original_title": "Avengers: Doomsday World Premiere", "popularity": 80.0, "adult": False, "video": False},
            ],
        )
        series = _write_gz_ndjson(
            folder / "series.json.gz",
            [
                {"id": 332379, "original_name": "Countdown to Avengers: Doomsday Official Podcast", "popularity": 4.43},
                {"id": 600001, "original_name": "Obscure Sci-Fi Drama", "popularity": 0.35},
                {"id": 600002, "original_name": "Rising New Series", "popularity": 18.5},
                {"id": 600003, "original_name": "Series World Premiere!", "popularity": 45.0},
            ],
        )
        target = folder / "tmdb_daily_export.sqlite3"
        summary = tmdb_daily_export.build_export_index(
            target,
            movie_path=movies,
            series_path=series,
            export_date=date(2026, 12, 21),
            observed_at=observed_at or datetime.now(timezone.utc),
        )
        self.assertEqual(summary["movie_count"], 3)
        self.assertEqual(summary["series_count"], 3)
        return target

    async def test_export_gate_blocks_remote_fallback_when_no_uningested_match_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = self._build_fixture(Path(tmp))

            # No series in daily export matches "Interstellar" -> verified empty (False).
            db = _FakeDB()
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Interstellar", "series", min_popularity=14.0, index_path=index_path
                ),
                False,
            )

            # World Premiere / adult / video entries were excluded during index build.
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Series World Premiere", "series", min_popularity=0.0, index_path=index_path
                ),
                False,
            )
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Blocked Adult Film", "movie", min_popularity=0.0, index_path=index_path
                ),
                False,
            )

            # Countdown to Avengers: Doomsday (332379) is already ingested locally -> False (0 TMDB calls!).
            db_ingested = _FakeDB(existing_ids=[332379])
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db_ingested, "avengers doomsday", "series", min_popularity=0.0, index_path=index_path
                ),
                False,
            )

            # Exact low-pop un-ingested title matches even with curated min_popularity=14,
            # and punctuation/diacritic variants match exact normalized titles.
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Quiet Indie Gem", "movie", min_popularity=14.0, index_path=index_path
                ),
                True,
            )
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Amelie The Lost Reel", "movie", min_popularity=14.0, index_path=index_path
                ),
                True,
            )

            # Non-exact prefix match respects popularity floor when curated, and passes when broadened (min_popularity=0).
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Obscure Sci-Fi", "series", min_popularity=14.0, index_path=index_path
                ),
                False,
            )
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Obscure Sci-Fi", "series", min_popularity=0.0, index_path=index_path
                ),
                True,
            )
            self.assertIs(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Rising New", "series", min_popularity=14.0, index_path=index_path
                ),
                True,
            )

    async def test_export_gate_fails_open_when_missing_stale_or_non_latin(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            db = _FakeDB()
            self.assertIsNone(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Doomsday", "series", index_path=folder / "missing.sqlite3"
                )
            )
            stale_path = self._build_fixture(
                folder, observed_at=datetime.now(timezone.utc) - timedelta(days=10)
            )
            self.assertIsNone(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "Doomsday", "series", index_path=stale_path
                )
            )
            fresh_path = self._build_fixture(folder)
            self.assertIsNone(
                await tmdb_daily_export.has_uningested_candidates(
                    db, "千と千尋", "movie", index_path=fresh_path
                )
            )

    async def test_browse_page_skips_remote_fallback_when_daily_export_proves_empty(self):
        db = _FakeDB()
        with (
            patch("core.config.settings.local_screen_search_enabled", True),
            patch("core.screen_local_search.local_screen_candidates", AsyncMock(return_value=([], False))),
            patch("core.browse.fetch_local_rows", AsyncMock(return_value=[])),
            patch("core.tmdb_daily_export.has_uningested_candidates", AsyncMock(return_value=False)) as gate,
            patch("core.browse.remote_page", AsyncMock(side_effect=AssertionError("remote_page must not run"))) as remote,
        ):
            response = await browse_page(
                db,
                None,
                term="Avengers Doomsday",
                media_type="series",
                page=1,
                source="",
                show_anime=True,
                key="fixture-key",
                genres=[],
                start=None,
                end=None,
                status="",
                provider=None,
                region="US",
                sort="popular",
                min_runtime=30,
                excluded_genres=[10767],
                min_popularity=14,
                min_votes=250,
                audience_curation=True,
            )
        gate.assert_awaited_once()
        remote.assert_not_awaited()
        self.assertEqual(response["results"], [])
        self.assertEqual(response["source"], "local")
        self.assertFalse(response["has_more"])

    async def test_browse_page_show_all_bypasses_daily_export_gate(self):
        db = _FakeDB()
        remote_item = {"id": 332379, "name": "Countdown to Avengers: Doomsday Official Podcast", "genre_ids": [10767]}
        with (
            patch("core.config.settings.local_screen_search_enabled", True),
            patch("core.tmdb_daily_export.has_uningested_candidates", AsyncMock(side_effect=AssertionError("gate must not run"))),
            patch("core.browse.remote_page", AsyncMock(return_value=({"page": 1, "total_pages": 1, "has_more": False}, [remote_item]))) as remote,
            patch("core.browse.fetch_local_rows", AsyncMock(return_value=[])),
            patch("core.browse.known_screen_titles", AsyncMock(return_value={})),
            patch("core.browse.attach_browse_editor", AsyncMock(return_value=False)),
        ):
            response = await browse_page(
                db,
                None,
                term="Countdown to Doomsday",
                media_type="series",
                page=1,
                source="",
                show_anime=True,
                key="fixture-key",
                genres=[],
                start=None,
                end=None,
                status="",
                provider=None,
                region="US",
                sort="popular",
                min_runtime=0,
                excluded_genres=[],
                min_popularity=0,
                min_votes=0,
                audience_curation=False,
            )
        remote.assert_awaited_once()
        self.assertEqual([r["tmdb_id"] for r in response["results"]], [332379])

    async def test_world_premiere_is_rejected_even_in_unfiltered_remote_merge_and_media_helpers(self):
        self.assertTrue(title_ends_with_world_premiere({"original_title": "Dune World Premiere"}))
        self.assertTrue(title_ends_with_world_premiere({"original_name": "Pilot World Premiere!"}))
        self.assertTrue(
            media_is_world_premiere(
                SimpleNamespace(title="Regular Name", original_title="Pilot World Premiere", tmdb_data={})
            )
        )
        self.assertTrue(
            media_is_world_premiere(
                SimpleNamespace(title="Regular Name", original_title=None, tmdb_data={"name": "Special World Premiere"})
            )
        )
        self.assertFalse(
            media_is_world_premiere(
                SimpleNamespace(title="World Premiere Redux", original_title="World Premieres", tmdb_data={})
            )
        )

        # Even if prefetched unfiltered remote items contain a World Premiere, browse_page drops it.
        db = _FakeDB()
        with (
            patch("core.browse.fetch_local_rows", AsyncMock(return_value=[])),
            patch("core.browse.known_screen_titles", AsyncMock(return_value={})),
            patch("core.browse.attach_browse_editor", AsyncMock(return_value=False)),
        ):
            response = await browse_page(
                db,
                None,
                term="Special",
                media_type="movie",
                page=1,
                source="",
                show_anime=True,
                key="fixture-key",
                prefetched=(
                    {"page": 1, "total_pages": 1, "has_more": False},
                    [{"id": 999, "title": "Special World Premiere", "adult": False}],
                ),
                genres=[],
                start=None,
                end=None,
                status="",
                provider=None,
                region="US",
                sort="popular",
                min_runtime=0,
                excluded_genres=[],
                min_popularity=0,
                min_votes=0,
                audience_curation=False,
            )
        self.assertEqual(response["results"], [])

    async def test_mirrored_title_rejects_world_premiere_with_404(self):
        from core.screen_local_search import mirrored_title

        fake_result = MagicMock()
        fake_result.one_or_none.return_value = (
            "Avengers World Premiere",
            {"adult": False, "source_active": True},
            {"id": 123, "title": "Avengers World Premiere", "genres": []},
        )
        db = SimpleNamespace(execute=AsyncMock(return_value=fake_result))
        with patch("core.config.settings.local_screen_search_enabled", True):
            with self.assertRaises(HTTPException) as ctx:
                await mirrored_title(db, "movie", 123, preview=True)
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()

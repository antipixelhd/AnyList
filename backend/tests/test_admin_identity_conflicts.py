import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Response

from routers.admin_identity_conflicts import (
    apply_identity_conflict,
    dismiss_identity_conflict,
    evaluate_identity_conflict,
)
from core.identity_correction import _MEDIA_CATALOGUE_NAMESPACES


class AdminIdentityConflictEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.snapshot = SimpleNamespace(
            id=7,
            payload={"duplicate_media_id": 11, "canonical_media_id": 12},
            coverage={"status": "held"},
        )
        self.db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
        self.admin = SimpleNamespace(id=42)

    def test_catalogue_namespace_guard_keeps_movie_and_series_ids_distinct(self):
        self.assertIn("tmdb.movie", _MEDIA_CATALOGUE_NAMESPACES["movie"])
        self.assertNotIn("tmdb.series", _MEDIA_CATALOGUE_NAMESPACES["movie"])
        self.assertIn("tvdb.series", _MEDIA_CATALOGUE_NAMESPACES["series"])

    async def test_evaluate_is_dry_run_and_returns_fresh_validation(self):
        evaluation = {"safe": False, "reasons": ["split_series_conflict"], "summary": {}}
        with patch(
            "routers.admin_identity_conflicts._snapshot_or_404",
            new=AsyncMock(return_value=self.snapshot),
        ), patch(
            "routers.admin_identity_conflicts.evaluate_relink",
            new=AsyncMock(return_value=evaluation),
        ) as evaluate:
            result = await evaluate_identity_conflict(7, self.db, Response())

        evaluate.assert_awaited_once_with(self.db, 11, 12)
        self.db.commit.assert_awaited_once()
        self.assertEqual(result["evaluation"], evaluation)
        self.assertEqual(self.snapshot.coverage["status"], "evaluated")

    async def test_apply_refuses_when_fresh_evaluation_is_unsafe(self):
        evaluation = {"safe": False, "reasons": ["conflicting_user_history:status"], "summary": {}}
        with patch(
            "routers.admin_identity_conflicts._snapshot_or_404",
            new=AsyncMock(return_value=self.snapshot),
        ), patch(
            "routers.admin_identity_conflicts.evaluate_relink",
            new=AsyncMock(return_value=evaluation),
        ), patch("routers.admin_identity_conflicts.apply_relink", new=AsyncMock()) as apply:
            with self.assertRaisesRegex(Exception, "Relink still requires review"):
                await apply_identity_conflict(7, self.db, self.admin, Response())

        apply.assert_not_awaited()
        self.db.commit.assert_not_awaited()

    async def test_dismiss_records_audit_without_mutating_media(self):
        with patch(
            "routers.admin_identity_conflicts._snapshot_or_404",
            new=AsyncMock(return_value=self.snapshot),
        ), patch(
            "routers.admin_identity_conflicts._record_snapshot",
            new=AsyncMock(),
        ) as audit:
            result = await dismiss_identity_conflict(7, self.db, self.admin, Response())

        self.assertTrue(result["dismissed"])
        self.assertEqual(self.snapshot.coverage["status"], "dismissed")
        audit.assert_awaited_once()
        self.db.commit.assert_awaited_once()

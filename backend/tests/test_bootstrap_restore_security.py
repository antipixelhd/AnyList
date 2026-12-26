import io
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from fastapi import HTTPException, UploadFile

from routers import auth


def _backup_file() -> UploadFile:
    return UploadFile(io.BytesIO(b"backup"), filename="restore.bak")


class BootstrapRestoreSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_is_disabled_without_operator_token(self) -> None:
        with patch.object(auth.app_settings, "bootstrap_restore_token", None):
            with self.assertRaises(HTTPException) as raised:
                await auth.bootstrap_restore(_backup_file(), None, AsyncMock())

        self.assertEqual(raised.exception.status_code, 503)

    async def test_restore_rejects_missing_or_invalid_operator_token(self) -> None:
        db = AsyncMock()
        with patch.object(auth.app_settings, "bootstrap_restore_token", "expected-token"):
            for supplied in (None, "wrong-token"):
                with self.subTest(supplied=supplied):
                    with self.assertRaises(HTTPException) as raised:
                        await auth.bootstrap_restore(_backup_file(), supplied, db)
                    self.assertEqual(raised.exception.status_code, 403)

        db.execute.assert_not_awaited()

    async def test_valid_restore_token_serializes_empty_database_restore(self) -> None:
        db = AsyncMock()
        db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one=lambda: 0))
        with (
            patch.object(auth.app_settings, "bootstrap_restore_token", "expected-token"),
            patch("routers.auth.lock_account_bootstrap", new_callable=AsyncMock) as lock,
            patch("routers.auth.restore_backup", new_callable=AsyncMock) as restore,
        ):
            result = await auth.bootstrap_restore(_backup_file(), "expected-token", db)

        self.assertEqual(result, {"status": "restored"})
        lock.assert_awaited_once_with(db)
        db.rollback.assert_awaited_once()
        restore.assert_awaited_once_with(b"backup")


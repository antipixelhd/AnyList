"""Focused preparation checks for the Rust read-path sidecar."""

import asyncio
import os
from pathlib import Path
import re
import subprocess
import time
import unittest
from unittest.mock import patch

import asyncpg

os.environ.setdefault("SECRET_KEY", "rust-sidecar-tests")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")

from core import ram_budget, read_model_ram


class RustSidecarRamTests(unittest.TestCase):
    def test_sidecar_disabled_preserves_existing_per_process_budget(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RUST_READ_SIDECAR", None)
            os.environ.pop("RUST_READ_RAM_BUDGET_MB", None)
            self.assertEqual(ram_budget.per_process_budget_mb(512, 1), 256)
            self.assertEqual(ram_budget.per_process_budget_mb(512, 0), 512)

    def test_sidecar_budget_is_deducted_before_worker_split(self):
        with patch.dict(
            os.environ,
            {"RUST_READ_SIDECAR": "yes", "RUST_READ_RAM_BUDGET_MB": "64"},
        ):
            self.assertEqual(ram_budget.per_process_budget_mb(512, 1), 224)
            self.assertEqual(ram_budget.per_process_budget_mb(512, 0), 448)

    def test_sidecar_budget_is_clamped_and_keeps_python_floor(self):
        with patch.dict(
            os.environ,
            {"RUST_READ_SIDECAR": "true", "RUST_READ_RAM_BUDGET_MB": "not-an-int"},
        ):
            self.assertEqual(ram_budget.per_process_budget_mb(100, 2), 16)
        with patch.dict(
            os.environ,
            {"RUST_READ_SIDECAR": "1", "RUST_READ_RAM_BUDGET_MB": "999999"},
        ):
            self.assertEqual(ram_budget.per_process_budget_mb(64, 1), 16)
            self.assertEqual(
                ram_budget.per_process_budget_mb(64, 1) * 2
                + min(999999, 64 - 32),
                64,
            )


class InvalidationPayloadTests(unittest.TestCase):
    def setUp(self):
        self._original_budget = ram_budget.budget_manager.budget_mb
        ram_budget.budget_manager.reconfigure(budget_mb=512)
        read_model_ram.clear()
        self.scope = "postgresql+asyncpg://localhost:5432/sidecar_unit"
        read_model_ram.mark_listener_connected(self.scope)

    def tearDown(self):
        read_model_ram.mark_listener_disconnected(self.scope)
        read_model_ram.clear()
        ram_budget.budget_manager.reconfigure(budget_mb=self._original_budget)

    def test_grant_payload_is_a_clean_noop(self):
        read_model_ram._doc_cache.set(
            (self.scope, "movie_detail", "1", "default", 1),
            {"payload": {"title": "kept"}},
            60,
        )
        self.assertEqual(read_model_ram.apply_invalidation_payload(self.scope, "grant|123"), 0)
        self.assertIsNotNone(
            read_model_ram._doc_cache.get((self.scope, "movie_detail", "1", "default", 1))
        )

    def test_auth_and_wildcard_payloads_invalidate_expected_entries(self):
        read_model_ram._auth_user_cache[(self.scope, 42)] = (
            time.monotonic(),
            {"user": {"id": 42}, "profile": None},
        )
        self.assertEqual(read_model_ram.apply_invalidation_payload(self.scope, "auth|42"), 1)
        self.assertNotIn((self.scope, 42), read_model_ram._auth_user_cache)

        read_model_ram._doc_cache.set(
            (self.scope, "movie_detail", "1", "default", 1),
            {"payload": {"title": "cleared"}},
            60,
        )
        self.assertGreaterEqual(read_model_ram.apply_invalidation_payload(self.scope, "*"), 1)
        self.assertEqual(len(read_model_ram._doc_cache), 0)


@unittest.skipUnless(
    os.getenv("RUN_RUST_SIDECAR_PG_INTEGRATION") == "1",
    "set RUN_RUST_SIDECAR_PG_INTEGRATION=1 to run the ephemeral PostgreSQL integration test",
)
class DeviceGrantNotifyDatabaseTests(unittest.IsolatedAsyncioTestCase):
    """Run the migration against a disposable PostgreSQL container."""

    async def test_device_grant_updates_notify_grant_and_auth(self):
        container = f"anylist-rust-sidecar-test-{os.getpid()}"
        repo = Path(__file__).resolve().parents[2]
        port = None
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    container,
                    "--publish",
                    "127.0.0.1::5432",
                    "--env",
                    "POSTGRES_USER=sidecar",
                    "--env",
                    "POSTGRES_PASSWORD=sidecar-password",
                    "--env",
                    "POSTGRES_DB=sidecar",
                    "postgres:16-alpine",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            for _ in range(60):
                result = subprocess.run(
                    ["docker", "port", container, "5432/tcp"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                match = re.search(r":(\d+)\s*$", result.stdout.strip())
                if match:
                    port = int(match.group(1))
                    break
                await asyncio.sleep(1)
            self.assertIsNotNone(port, "Docker did not publish PostgreSQL")
            database_url = f"postgresql+asyncpg://sidecar:sidecar-password@127.0.0.1:{port}/sidecar"
            for _ in range(60):
                try:
                    conn = await asyncpg.connect(database_url.replace("+asyncpg", ""))
                    await conn.close()
                    break
                except (OSError, asyncpg.PostgresError):
                    await asyncio.sleep(1)
            else:
                self.fail("PostgreSQL container did not become ready")

            env = os.environ.copy()
            env["DATABASE_URL"] = database_url
            common_dir = subprocess.check_output(
                ["git", "rev-parse", "--git-common-dir"], cwd=repo, text=True
            ).strip()
            common_git = Path(common_dir)
            if not common_git.is_absolute():
                common_git = (repo / common_git).resolve()
            main_workspace = common_git.parent
            subprocess.run(
                [
                    str(main_workspace / ".venv" / "Scripts" / "python.exe"),
                    "-m",
                    "alembic",
                    "upgrade",
                    "head",
                ],
                cwd=repo / "backend",
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=300,
            )

            conn = await asyncpg.connect(database_url.replace("+asyncpg", ""))
            notifications: list[str] = []
            got_notifications = asyncio.Event()

            def on_notify(_connection, _pid, _channel, payload):
                notifications.append(payload)
                if len(notifications) >= 6:
                    got_notifications.set()

            await conn.add_listener("anylist_rm_inval", on_notify)
            await conn.execute(
                """
                INSERT INTO users (id, email, username, password_hash, api_key, role)
                VALUES (42, 'sidecar@example.com', 'sidecar-user', 'hash', 'sidecar-key', 'user')
                """
            )
            row = await conn.fetchrow(
                """
                INSERT INTO oauth_device_grants
                    (device_code_hash, user_code, client_name, scope, status, interval, user_id, expires_at)
                VALUES ('device-hash', 'SIDE1234', 'test-client', 'write', 'pending', 5, 42, now() + interval '1 hour')
                RETURNING id
                """
            )
            grant_id = row["id"]
            await conn.execute("UPDATE oauth_device_grants SET status = 'approved' WHERE id = $1", grant_id)
            await conn.execute("UPDATE oauth_device_grants SET revoked_at = now() WHERE id = $1", grant_id)
            await conn.execute("DELETE FROM oauth_device_grants WHERE id = $1", grant_id)
            await asyncio.wait_for(got_notifications.wait(), timeout=10)
            self.assertEqual(
                notifications,
                [
                    f"grant|{grant_id}",
                    "auth|42",
                    f"grant|{grant_id}",
                    "auth|42",
                    f"grant|{grant_id}",
                    "auth|42",
                ],
            )
            await conn.close()
        finally:
            subprocess.run(["docker", "rm", "--force", container], check=False, capture_output=True)


if __name__ == "__main__":
    unittest.main()

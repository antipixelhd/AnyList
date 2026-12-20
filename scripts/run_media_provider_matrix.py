"""Run AnyList sync checks with fixture accounts and a private, ephemeral database."""

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1] / "backend"
PROVIDERS = {
    "jellyfin": "jellyfin media_browser_sync",
    "plex": "plex plex_login plex_watchlist",
    "nuvio": "nuvio nuvio_payloads nuvio_projection nuvio_profile_settings nuvio_removals nuvio_sessions nuvio_visibility nuvio_watched_only",
    "stremio": "stremio stremio_payloads stremio_delivery stremio_removals",
    "arvio": "arvio arvio_payloads",
    "trakt": "trakt trakt_auth trakt_export",
    "simkl": "simkl",
    "mdblist": "mdblist mdblist_payloads",
    "bingebase": "bingebase",
    "steam": "steam steam_wishlist_pg game_steam_progress_pg",
}
SHARED = """media_provider_matrix account_sync sync_connection_routes pull_cycle
multiple_stream_connections sync_reconciliation cloud_push_runner_gates
watch_delivery watched_push_back watch_echo watchlist_reconcile stream_actions
stream_action_retry stream_watch_writes streaming_clear_adapters streaming_duplicates
scrobble_delivery tracking_delivery sync connection_imports webhook_payloads webhooks kodi_webhook_auth
outbound_projection watch_state_policy rating_projection import_ratings sync_job_reliability"""


@contextmanager
def disposable_database():
    # Always allocate our own container. Never migrate a caller-supplied database.
    password = secrets.token_hex(24)
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "--publish",
            "127.0.0.1::5432",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_DB=anylist_test",
            "postgres:16-alpine",
        ],
        env=dict(os.environ, POSTGRES_PASSWORD=password),
        text=True,
    ).strip()
    try:
        port = (
            subprocess.check_output(["docker", "port", container, "5432/tcp"], text=True)
            .strip()
            .split(":")[-1]
        )
        for _ in range(60):
            if (
                subprocess.call(
                    [
                        "docker",
                        "exec",
                        container,
                        "pg_isready",
                        "-q",
                        "-h",
                        "127.0.0.1",
                        "-U",
                        "postgres",
                        "-d",
                        "anylist_test",
                    ]
                )
                == 0
            ):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("The disposable PostgreSQL instance did not start")
        yield f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{int(port)}/anylist_test"
    finally:
        subprocess.run(["docker", "stop", "-t", "1", container], check=True, stdout=subprocess.DEVNULL)


def run(providers, directory, url, args, report):
    import httpx
    from alembic import command
    from alembic.config import Config
    from pydantic_settings import DotEnvSettingsSource

    original = httpx.AsyncHTTPTransport.handle_async_request

    async def isolated(transport, request):
        if args.local and request.url.host == "127.0.0.1":
            return await original(transport, request)
        raise AssertionError("Unexpected external request")

    def reject(*args, **kwargs):
        raise AssertionError("Unexpected external HTTP request in provider tests")

    config = {
        "DATABASE_URL": url,
        "TRACKING_TEST_DATABASE_URL": url,
        "GAMES_TEST_DATABASE_URL": url,
        "SECRET_KEY": secrets.token_hex(32),
        "DATA_DIR": directory,
        "PYTHON_DOTENV_DISABLED": "1",
    }
    # Keep only OS and Docker settings needed to run the fixture tools.
    for key in (
        "PATH",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "COMSPEC",
        "PATHEXT",
        "DOCKER_CONFIG",
        "DOCKER_CONTEXT",
    ):
        if key in os.environ:
            config[key] = os.environ[key]
    with (
        patch.dict(os.environ, config, clear=True),
        patch("dotenv.load_dotenv", return_value=False),
        patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", isolated),
        patch.object(httpx.HTTPTransport, "handle_request", reject),
        patch("urllib.request.OpenerDirector.open", reject),
        patch("http.client.HTTPSConnection.connect", reject),
    ):
        command.upgrade(Config("alembic.ini"), "head")
        modules = {"media_provider_matrix"} if args.readbacks_only else set(SHARED.split())
        if args.extended:
            modules.update(("tracking_api", "steam_pg"))
        for provider in providers:
            modules.update(PROVIDERS[provider].split())
        suite = unittest.defaultTestLoader.loadTestsFromNames(["test_" + name for name in sorted(modules)])
        if args.local:
            import disposable_media_servers

            disposable_media_servers.UNVERIFIED.clear()
            report["unverified"] = disposable_media_servers.UNVERIFIED
            report["capabilities"] = disposable_media_servers.CAPABILITIES
            suite.addTests(unittest.defaultTestLoader.loadTestsFromName("disposable_media_servers"))

        class MatrixResult(unittest.TextTestResult):
            def addSuccess(self, test):
                super().addSuccess(test)
                if test.__class__.__module__ in {"test_media_provider_matrix", "disposable_media_servers"}:
                    report["completed_scenarios"].append(test.id())

        return unittest.TextTestRunner(buffer=True, resultclass=MatrixResult).run(suite)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        action="append",
        choices=sorted(PROVIDERS),
        help="include these provider unit suites alongside shared integration tests",
    )
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--readbacks-only", action="store_true", help="run just the new cross-provider scenarios"
    )
    parser.add_argument("--strict", action="store_true", help="fail also on known unverified provider states")
    parser.add_argument("--local", action="store_true", help="also start a real disposable Jellyfin server")
    parser.add_argument(
        "--extended", action="store_true", help="include full tracking API and Steam database suites"
    )
    args = parser.parse_args()
    output = args.json.resolve() if args.json else None
    os.chdir(BACKEND)
    sys.path[:0] = [str(BACKEND), str(BACKEND / "tests")]
    if args.readbacks_only and (args.provider or args.extended):
        parser.error("--readbacks-only cannot be combined with --provider or --extended")
    providers = [] if args.readbacks_only else sorted(set(args.provider or PROVIDERS))
    started = time.monotonic()
    report = {
        "provider_suites": providers,
        "local_servers": args.local,
        "extended": args.extended,
        "strict": args.strict,
        "unverified": [],
        "capabilities": [],
        "completed_scenarios": [],
        "successful": False,
    }
    try:
        with disposable_database() as url, tempfile.TemporaryDirectory() as directory:
            result = run(providers, directory, url, args, report)
        report.update(
            tests_run=result.testsRun,
            failures=[str(test) for test, _ in result.failures],
            errors=[str(test) for test, _ in result.errors],
            skipped=[str(test) for test, _ in result.skipped],
            successful=result.wasSuccessful()
            and not result.skipped
            and not (args.strict and report["unverified"]),
        )
    finally:
        report["seconds"] = round(time.monotonic() - started, 2)
        data = json.dumps(report, indent=2)
        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(data + "\n", encoding="utf-8")
        print(data)
    return 0 if report["successful"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

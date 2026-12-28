"""Run AnyList sync checks with fixture accounts and a private, ephemeral database."""

import argparse
import concurrent.futures
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1] / "backend"
REPO_ROOT = BACKEND.parent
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


def validate_disposable_database_url(url: str) -> str:
    """Accept only an explicitly local, test-named PostgreSQL database."""
    if not url or not isinstance(url, str):
        raise ValueError("a disposable PostgreSQL URL is required")
    parsed = urlsplit(url)
    if parsed.scheme not in {"postgresql", "postgresql+asyncpg", "postgres"}:
        raise ValueError("reuse database URL must use PostgreSQL")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("reuse database must be on loopback")
    database = (parsed.path or "").strip("/").lower()
    if not database or "test" not in database or database in {"postgres", "template0", "template1"}:
        raise ValueError("reuse database must have a test database name")
    return url


def partition_provider_groups(providers, workers: int):
    """Split provider suites into at most ``workers`` balanced groups."""
    names = list(dict.fromkeys(providers))
    workers = max(1, min(int(workers), len(names) or 1))
    groups = [[] for _ in range(workers)]
    for index, provider in enumerate(names):
        groups[index % workers].append(provider)
    return [group for group in groups if group]


@contextmanager
def disposable_database(reuse_url=None):
    if reuse_url:
        yield validate_disposable_database_url(reuse_url)
        return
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
            "/var/lib/postgresql/data:rw,size=256m",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_DB=anylist_test",
            "postgres:16-alpine",
            "-c", "fsync=off",
            "-c", "synchronous_commit=off",
            "-c", "full_page_writes=off",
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
        for _ in range(40):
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
            time.sleep(0.25)
        else:
            raise RuntimeError("The disposable PostgreSQL instance did not start")
        yield f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{int(port)}/anylist_test"
    finally:
        subprocess.run(
            ["docker", "stop", "-t", "1", container],
            check=True,
            stdout=subprocess.DEVNULL,
        )


def run(providers, directory, url, args, report, include_shared=True):
    import httpx
    from alembic import command
    from alembic.config import Config
    from pydantic_settings import DotEnvSettingsSource

    original = httpx.AsyncHTTPTransport.handle_async_request

    async def isolated(transport, request):
        if args.live and request.url.scheme == "https":
            return await original(transport, request)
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
    if args.live:
        config.update(parse_live_env(args.env_file))
        if not url:
            config["DATABASE_URL"] = "postgresql+asyncpg://127.0.0.1:1/anylist_test"
            del config["TRACKING_TEST_DATABASE_URL"], config["GAMES_TEST_DATABASE_URL"]
    with (
        patch.dict(os.environ, config, clear=True),
        patch("dotenv.load_dotenv", return_value=False),
        patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", isolated),
        patch.object(httpx.HTTPTransport, "handle_request", reject),
        patch("urllib.request.OpenerDirector.open", reject),
        patch("http.client.HTTPSConnection.connect", reject),
    ):
        if url:
            command.upgrade(Config("alembic.ini"), "head")
        if args.live:
            import live_media_providers

            return live_media_providers.run_live_checks(report, bool(url))
        modules = {"media_provider_matrix"} if args.readbacks_only else (set(SHARED.split()) if include_shared else set())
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
                if test.__class__.__module__ in {
                    "test_media_provider_matrix",
                    "disposable_media_servers",
                }:
                    report["completed_scenarios"].append(test.id())

        return unittest.TextTestRunner(buffer=True, resultclass=MatrixResult).run(suite)


def parse_live_env(path: Path) -> dict[str, str]:
    """Read only the explicitly supported live-test variables."""
    allowed = {
        "ANYLIST_TEST_STREMIO_EMAIL",
        "ANYLIST_TEST_STREMIO_PASSWORD",
        "ANYLIST_TEST_NUVIO_EMAIL",
        "ANYLIST_TEST_NUVIO_PASSWORD",
        "ANYLIST_TEST_NUVIO_EMPTY_PROFILE_INDEX",
        "ANYLIST_TEST_NUVIO_JELLYFIN_PROFILE_INDEX",
        "ANYLIST_TEST_ARVIO_EMAIL",
        "ANYLIST_TEST_ARVIO_PASSWORD",
        "ANYLIST_TEST_JELLYFIN_URL",
        "ANYLIST_TEST_JELLYFIN_USER_ID",
        "ANYLIST_TEST_JELLYFIN_PASSWORD",
        "ANYLIST_TEST_MDBLIST_API_KEY",
        "ANYLIST_TEST_TRAKT_CLIENT_ID",
        "ANYLIST_TEST_TRAKT_ACCESS_TOKEN",
        "ANYLIST_TEST_SIMKL_CLIENT_ID",
        "ANYLIST_TEST_SIMKL_ACCESS_TOKEN",
    }
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in allowed:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key] = value
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reuse-db",
        nargs="?",
        const=os.environ.get("ANYLIST_DISPOSABLE_DATABASE_URL"),
        default=None,
        metavar="URL",
        help="reuse an already-running loopback test database (or ANYLIST_DISPOSABLE_DATABASE_URL)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="run independent provider groups concurrently, bounded to this worker count",
    )
    parser.add_argument(
        "--provider",
        action="append",
        choices=sorted(PROVIDERS),
        help="include these provider unit suites alongside shared integration tests",
    )
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--live",
        action="store_true",
        help="opt in to live provider checks using the ignored .env.test",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=REPO_ROOT / ".env.test",
        help="live credentials file, used only with --live (default: repository .env.test)",
    )
    parser.add_argument(
        "--readbacks-only",
        action="store_true",
        help="run just the new cross-provider scenarios",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail also on known unverified provider states",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="also start a real disposable Jellyfin server",
    )
    parser.add_argument(
        "--extended",
        action="store_true",
        help="include full tracking API and Steam database suites",
    )
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.reuse_db:
        try:
            args.reuse_db = validate_disposable_database_url(args.reuse_db)
        except ValueError as exc:
            parser.error(str(exc))
    elif "--reuse-db" in sys.argv and not os.environ.get("ANYLIST_DISPOSABLE_DATABASE_URL"):
        parser.error("--reuse-db requires URL or ANYLIST_DISPOSABLE_DATABASE_URL")
    if args.live and args.reuse_db:
        parser.error("--reuse-db cannot be combined with --live")
    output = args.json.resolve() if args.json else None
    if args.live:
        args.env_file = args.env_file.resolve()
        if output == args.env_file:
            parser.error("Choose a report path separate from the credentials file")
    os.chdir(BACKEND)
    sys.path[:0] = [str(BACKEND), str(BACKEND / "tests")]
    if args.readbacks_only and (args.provider or args.extended):
        parser.error("--readbacks-only cannot be combined with --provider or --extended")
    if args.live and (args.readbacks_only or args.provider or args.extended or args.local):
        parser.error("--live cannot be combined with --readbacks-only, --provider, --extended or --local")
    providers = [] if args.readbacks_only or args.live else sorted(set(args.provider or PROVIDERS))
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
        with ExitStack() as stack:
            directory = stack.enter_context(tempfile.TemporaryDirectory())
            if args.live:
                report["live"] = True
                # Provider libraries may include credentials in exception chains,
                # HTTP logs and stdout. Emit only the structured results below.
                sink = stack.enter_context(open(os.devnull, "w"))
                stack.enter_context(redirect_stdout(sink))
                stack.enter_context(redirect_stderr(sink))
                stack.callback(logging.disable, logging.root.manager.disable)
                logging.disable(logging.CRITICAL)
                try:
                    url = stack.enter_context(disposable_database(args.reuse_db))
                except (OSError, subprocess.CalledProcessError, RuntimeError):
                    report["unverified"].append("docker: unavailable, skipping AnyList database overlap")
                    url = None
            else:
                url = stack.enter_context(disposable_database(args.reuse_db))
            if args.workers > 1 and len(providers) > 1 and not args.live and not args.readbacks_only:
                # Shared integration state stays serial. Only provider-specific suites
                # are dispatched, and each worker receives a bounded provider group.
                shared_result = run([], directory, url, args, report, True)
                groups = partition_provider_groups(providers, args.workers)
                with concurrent.futures.ThreadPoolExecutor(max_workers=len(groups)) as executor:
                    futures = [executor.submit(run, group, directory, url, args, report, False) for group in groups]
                    results = [future.result() for future in futures]
                all_results = [shared_result, *results]
                class CombinedResult:
                    testsRun = sum(item.testsRun for item in all_results)
                    failures = [failure for item in all_results for failure in item.failures]
                    errors = [error for item in all_results for error in item.errors]
                    skipped = [skip for item in all_results for skip in item.skipped]
                    def wasSuccessful(self):
                        return all(item.wasSuccessful() for item in all_results)
                result = CombinedResult()
            else:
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
    except Exception as exc:
        if not args.live:
            raise
        report["unverified"].append(f"live setup or teardown failed ({type(exc).__name__})")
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

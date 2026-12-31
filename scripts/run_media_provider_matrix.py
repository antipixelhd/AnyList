"""Run AnyList sync checks with fixture accounts and a private, ephemeral database."""

import argparse
import asyncio
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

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


TEST_MODULE_WEIGHTS = {
    "test_steam_wishlist_pg": 2.0,
    "test_game_steam_progress_pg": 2.0,
    "test_media_provider_matrix": 1.6,
    "test_nuvio_removals": 0.75,
    "test_nuvio_watched_only": 0.75,
    "test_stremio_removals": 0.70,
    "test_account_sync": 0.45,
    "test_sync_reconciliation": 0.45,
    "test_connection_imports": 0.35,
    "test_multiple_stream_connections": 0.25,
    "test_sync": 0.20,
    "test_watch_delivery": 0.25,
    "test_streaming_duplicates": 0.25,
}


def validate_disposable_database_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"postgresql", "postgresql+asyncpg"}:
        raise ValueError("Disposable database URL must use postgresql or postgresql+asyncpg")
    if parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError("Disposable database URL must target loopback (127.0.0.1 or localhost)")
    db_name = parsed.path.lstrip("/")
    if not db_name.startswith("anylist_test"):
        raise ValueError("Disposable database name must start with anylist_test")
    return url.strip()


def _swap_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def _flatten_suite(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten_suite(item)
        else:
            yield item


def partition_test_ids(test_ids: list[str], workers: int) -> list[list[str]]:
    if workers < 1:
        raise ValueError("workers must be at least 1")
    bucket_count = min(workers, len(test_ids))
    if bucket_count == 0:
        return []
    bins: list[list[tuple[int, str]]] = [[] for _ in range(bucket_count)]
    loads = [0.0] * bucket_count
    weighted = sorted(
        enumerate(test_ids),
        key=lambda item: (-TEST_MODULE_WEIGHTS.get(item[1].split(".", 1)[0], 0.15), item[0]),
    )
    for pos, test_id in weighted:
        target = min(range(bucket_count), key=lambda idx: (loads[idx], idx))
        bins[target].append((pos, test_id))
        loads[target] += TEST_MODULE_WEIGHTS.get(test_id.split(".", 1)[0], 0.15)
    for bucket in bins:
        bucket.sort(key=lambda item: item[0])
    return [[test_id for _, test_id in bucket] for bucket in bins]


def _clone_worker_databases(url: str, count: int) -> list[str]:
    import asyncpg

    parts = urlsplit(url.replace("+asyncpg", ""))
    maintenance = urlunsplit((parts.scheme, parts.netloc, "/postgres", parts.query, parts.fragment))
    source_name = parts.path.rsplit("/", 1)[-1]
    suffix = secrets.token_hex(4)
    names = [f"{source_name}_m{suffix}_{i}" for i in range(count)]

    async def clone():
        conn = await asyncpg.connect(maintenance)
        try:
            for setting in (
                "ALTER SYSTEM SET fsync = off",
                "ALTER SYSTEM SET full_page_writes = off",
                "ALTER SYSTEM SET synchronous_commit = off",
                "ALTER SYSTEM SET autovacuum = off",
            ):
                try:
                    await conn.execute(setting)
                except Exception:
                    break
            else:
                try:
                    await conn.execute("SELECT pg_reload_conf()")
                except Exception:
                    pass
            await conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()",
                source_name,
            )
            for name in names:
                await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                await conn.execute(f'CREATE DATABASE "{name}" TEMPLATE "{source_name}"')
        finally:
            await conn.close()

    asyncio.run(clone())
    return names


def _drop_worker_databases(url: str, names: list[str]) -> None:
    if not names:
        return
    try:
        import asyncpg

        parts = urlsplit(url.replace("+asyncpg", ""))
        maintenance = urlunsplit((parts.scheme, parts.netloc, "/postgres", parts.query, parts.fragment))

        async def drop():
            conn = await asyncpg.connect(maintenance)
            try:
                for name in names:
                    await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            finally:
                await conn.close()

        asyncio.run(drop())
    except Exception as exc:
        print(f"Warning: could not drop provider matrix worker databases: {exc}", file=sys.stderr)


def merge_worker_reports(reports: list[dict]) -> dict:
    merged = {
        "tests_run": sum(item.get("tests_run", 0) for item in reports),
        "failures": [f for item in reports for f in item.get("failures", [])],
        "errors": [e for item in reports for e in item.get("errors", [])],
        "skipped": [s for item in reports for s in item.get("skipped", [])],
        "completed_scenarios": sorted(
            s for item in reports for s in item.get("completed_scenarios", [])
        ),
        "unverified": [u for item in reports for u in item.get("unverified", [])],
        "capabilities": [c for item in reports for c in item.get("capabilities", [])],
    }
    merged["successful"] = (
        all(item.get("successful", False) for item in reports)
        and not merged["failures"]
        and not merged["errors"]
        and not merged["skipped"]
    )
    return merged


@contextmanager
def disposable_database(existing_url: str | None = None):
    if existing_url:
        yield validate_disposable_database_url(existing_url)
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


def run(providers, directory, url, args, report, *, test_ids=None, skip_migrate=False):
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
        "PGOPTIONS",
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
        if url and not skip_migrate:
            command.upgrade(Config("alembic.ini"), "head")
        if args.live:
            import live_media_providers

            return live_media_providers.run_live_checks(report, bool(url))
        if test_ids is not None:
            suite = unittest.defaultTestLoader.loadTestsFromNames(test_ids)
        else:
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
    parser.add_argument(
        "--database-url",
        help="reuse an already running loopback disposable PostgreSQL database (anylist_test*)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="number of isolated worker processes with cloned databases (default: 1)",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=0,
        help="0-based shard index when splitting the matrix across CI runners",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=1,
        help="total shard count when splitting the matrix across CI runners",
    )
    parser.add_argument(
        "--worker-ids",
        type=Path,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.shard_count < 1 or not (0 <= args.shard_index < args.shard_count):
        parser.error("--shard-index must be in 0..shard-count-1")
    if args.database_url:
        try:
            args.database_url = validate_disposable_database_url(args.database_url)
        except ValueError as exc:
            parser.error(str(exc))
    if args.live and args.database_url:
        parser.error("--database-url cannot be combined with --live")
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
                    url = stack.enter_context(disposable_database())
                except (OSError, subprocess.CalledProcessError, RuntimeError):
                    report["unverified"].append("docker: unavailable, skipping AnyList database overlap")
                    url = None
            else:
                url = stack.enter_context(disposable_database(args.database_url))
            if args.worker_ids is not None:
                worker_test_ids = json.loads(args.worker_ids.read_text(encoding="utf-8"))
                result = run(
                    providers,
                    directory,
                    url,
                    args,
                    report,
                    test_ids=worker_test_ids,
                    skip_migrate=True,
                )
            elif args.workers > 1 and not args.live and not args.local and url:
                from alembic import command
                from alembic.config import Config
                from pydantic_settings import DotEnvSettingsSource

                with (
                    patch.dict(
                        os.environ,
                        {
                            **os.environ,
                            "DATABASE_URL": url,
                            "TRACKING_TEST_DATABASE_URL": url,
                            "GAMES_TEST_DATABASE_URL": url,
                            "SECRET_KEY": secrets.token_hex(32),
                            "DATA_DIR": directory,
                            "PYTHON_DOTENV_DISABLED": "1",
                        },
                        clear=True,
                    ),
                    patch("dotenv.load_dotenv", return_value=False),
                    patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}),
                ):
                    command.upgrade(Config("alembic.ini"), "head")
                    modules = {"media_provider_matrix"} if args.readbacks_only else set(SHARED.split())
                    if args.extended:
                        modules.update(("tracking_api", "steam_pg"))
                    for provider in providers:
                        modules.update(PROVIDERS[provider].split())
                    discovered = unittest.defaultTestLoader.loadTestsFromNames(
                        ["test_" + name for name in sorted(modules)]
                    )
                    all_ids = [test.id() for test in _flatten_suite(discovered)]
                if args.shard_count > 1:
                    shard_buckets = partition_test_ids(all_ids, args.shard_count)
                    all_ids = shard_buckets[args.shard_index] if args.shard_index < len(shard_buckets) else []
                buckets = partition_test_ids(all_ids, args.workers)
                db_names = _clone_worker_databases(url, len(buckets))
                worker_reports = []
                try:
                    processes = []
                    for i, bucket in enumerate(buckets):
                        ids_path = Path(directory) / f"worker-ids-{i}.json"
                        out_path = Path(directory) / f"worker-report-{i}.json"
                        ids_path.write_text(json.dumps(bucket), encoding="utf-8")
                        worker_url = _swap_database(url, db_names[i])
                        cmd = [
                            sys.executable,
                            str(Path(__file__).resolve()),
                            "--worker-ids",
                            str(ids_path),
                            "--database-url",
                            worker_url,
                            "--json",
                            str(out_path),
                        ]
                        if args.strict:
                            cmd.append("--strict")
                        processes.append((subprocess.Popen(cmd, cwd=str(BACKEND)), out_path))
                    for proc, out_path in processes:
                        proc.wait()
                        if not out_path.is_file():
                            raise RuntimeError(
                                f"Provider matrix worker exited with code {proc.returncode} without writing report"
                            )
                        worker_reports.append(json.loads(out_path.read_text(encoding="utf-8")))
                finally:
                    _drop_worker_databases(url, db_names)
                merged = merge_worker_reports(worker_reports)
                report.update(merged)
                report["successful"] = merged["successful"] and not (
                    args.strict and report["unverified"]
                )
                result = None
            else:
                result = run(providers, directory, url, args, report)
        if result is not None:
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

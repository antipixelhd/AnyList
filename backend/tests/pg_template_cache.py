"""Per-worker PostgreSQL template database cache for disposable PG test suites.

Instead of running Base.metadata.create_all() and 12-25 Alembic migrations from
scratch on every single test method (3.5-5.5s per test), this builds each
fixture's schema + migrations + seed rows ONCE per worker process inside a
disposable template database and clones it per test via
`CREATE DATABASE ... TEMPLATE ...` (~30-60ms on tmpfs).

Every test still receives a completely isolated database, preserving full DDL
isolation for migration downgrade/upgrade and schema-mutation tests. Falls back
gracefully to per-test schemas when CREATE DATABASE is not permitted.
"""
from __future__ import annotations

import atexit
import asyncio
import os
import re
import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

_TEMPLATES: dict[tuple[str, str], tuple[str, dict]] = {}
_CREATED_TEMPLATES: list[tuple[str, str]] = []
_TEMPLATE_DISABLED_URLS: set[str] = set()
_ATEXIT_REGISTERED = False


def _maintenance_url(url: str) -> str:
    parts = urlsplit(url.replace("+asyncpg", ""))
    return urlunsplit((parts.scheme, parts.netloc, "/postgres", parts.query, parts.fragment))


def swap_database(url: str, db_name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + db_name, parts.query, parts.fragment))


def _validate_disposable_url(url: str) -> None:
    parts = urlsplit(url)
    db_name = parts.path.lstrip("/")
    is_loopback = parts.hostname in {"127.0.0.1", "localhost"}
    is_catalogue = parts.port == 55449 and db_name == "catalogue_test"
    if not (is_loopback and (db_name.startswith("anylist_test") or is_catalogue)):
        raise RuntimeError(f"Refusing to manage template databases on non-disposable DB: {db_name!r}")


def _templates_disabled() -> bool:
    return os.getenv("ANYLIST_TEST_DISABLE_PG_TEMPLATES", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _safe_slug(name: str, max_len: int = 16) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "tpl"
    return slug[:max_len]


def _cleanup_templates() -> None:
    if not _CREATED_TEMPLATES:
        return
    by_url: dict[str, list[str]] = {}
    for base_url, db_name in _CREATED_TEMPLATES:
        by_url.setdefault(base_url, []).append(db_name)
    _CREATED_TEMPLATES.clear()
    for base_url, names in by_url.items():
        async def _drop_all(u: str, dbs: list[str]) -> None:
            conn = await asyncpg.connect(_maintenance_url(u))
            try:
                for db_name in dbs:
                    await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
            finally:
                await conn.close()

        try:
            asyncio.run(_drop_all(base_url, names))
        except Exception:
            pass


def _ensure_atexit() -> None:
    global _ATEXIT_REGISTERED
    if not _ATEXIT_REGISTERED:
        atexit.register(_cleanup_templates)
        _ATEXIT_REGISTERED = True


async def _terminate_connections(conn: asyncpg.Connection, db_name: str) -> None:
    await conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = $1 AND pid <> pg_backend_pid()",
        db_name,
    )


async def ensure_template(
    base_url: str,
    template_key: str,
    schema: str,
    builder,
    *,
    parent_key: str | None = None,
) -> tuple[str | None, dict | None]:
    """Ensure a per-worker template DB exists and return (template_db_name, metadata)."""
    if _templates_disabled() or base_url in _TEMPLATE_DISABLED_URLS:
        return None, None
    _validate_disposable_url(base_url)
    cache_key = (base_url, template_key)
    cached = _TEMPLATES.get(cache_key)
    if cached is not None:
        return cached

    source_db = urlsplit(base_url).path.lstrip("/")
    parent_db = source_db or "template0"
    parent_meta: dict = {}
    if parent_key is not None:
        parent_cached = _TEMPLATES.get((base_url, parent_key))
        if parent_cached is None:
            raise RuntimeError(f"Parent template {parent_key!r} must be initialized first")
        parent_db, parent_meta = parent_cached

    tpl_db = f"tpl_{_safe_slug(template_key, 18)}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    maint = _maintenance_url(base_url)
    try:
        conn = await asyncpg.connect(maint)
    except Exception:
        _TEMPLATE_DISABLED_URLS.add(base_url)
        return None, None

    try:
        try:
            if parent_db == "template0":
                await conn.execute(f'CREATE DATABASE "{tpl_db}" TEMPLATE template0')
            else:
                await _terminate_connections(conn, parent_db)
                await conn.execute(f'CREATE DATABASE "{tpl_db}" TEMPLATE "{parent_db}"')
        except (asyncpg.InsufficientPrivilegeError, asyncpg.FeatureNotSupportedError):
            _TEMPLATE_DISABLED_URLS.add(base_url)
            return None, None
    finally:
        await conn.close()

    tpl_url = swap_database(base_url, tpl_db)
    try:
        if parent_key is None:
            admin = create_async_engine(tpl_url)
            try:
                async with admin.begin() as aconn:
                    await aconn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                    await aconn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
            finally:
                await admin.dispose()

        setup_engine = create_async_engine(
            tpl_url,
            connect_args={"server_settings": {"search_path": f"{schema},public"}},
        )
        try:
            meta = await builder(setup_engine, dict(parent_meta))
        finally:
            await setup_engine.dispose()

        conn = await asyncpg.connect(maint)
        try:
            await _terminate_connections(conn, tpl_db)
        finally:
            await conn.close()
    except BaseException:
        try:
            conn = await asyncpg.connect(maint)
            try:
                await conn.execute(f'DROP DATABASE IF EXISTS "{tpl_db}" WITH (FORCE)')
            finally:
                await conn.close()
        except Exception:
            pass
        raise

    _ensure_atexit()
    result_meta = meta if meta is not None else dict(parent_meta)
    _TEMPLATES[cache_key] = (tpl_db, result_meta)
    _CREATED_TEMPLATES.append((base_url, tpl_db))
    return tpl_db, result_meta


async def clone_from_template(base_url: str, template_db: str, prefix: str) -> tuple[str, str]:
    """Clone an isolated per-test database from an existing template DB."""
    db_name = f"t_{_safe_slug(prefix, 12)}_{uuid.uuid4().hex[:16]}"
    conn = await asyncpg.connect(_maintenance_url(base_url))
    try:
        await conn.execute(f'CREATE DATABASE "{db_name}" TEMPLATE "{template_db}"')
    finally:
        await conn.close()
    return db_name, swap_database(base_url, db_name)


async def drop_cloned_database(base_url: str, db_name: str) -> None:
    """Drop an ephemeral per-test cloned database."""
    _validate_disposable_url(base_url)
    conn = await asyncpg.connect(_maintenance_url(base_url))
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await conn.close()

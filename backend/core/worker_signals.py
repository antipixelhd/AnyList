"""Unified in-process and PostgreSQL LISTEN/NOTIFY wakeups for background workers."""

import asyncio
from contextlib import asynccontextmanager
import logging
from weakref import WeakKeyDictionary

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

log = logging.getLogger(__name__)
CHANNEL = "anylist_work_wake"
LISTENER_KEEPALIVE = 60
_events: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Event]] = WeakKeyDictionary()
_COMMIT_KEY = "_worker_signals_commit"
_NOTIFY_KEY = "_worker_signals_notify"


def snapshot_topic(provider: str, kind: str) -> str:
    return f"snapshot:{provider}:{kind}"


def _loop_events() -> dict[str, asyncio.Event] | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    bucket = _events.get(loop)
    if bucket is None:
        bucket = {}
        _events[loop] = bucket
    return bucket


def event_for(topic: str) -> asyncio.Event:
    bucket = _loop_events()
    if bucket is None:
        return asyncio.Event()
    ev = bucket.get(topic)
    if ev is None:
        ev = asyncio.Event()
        bucket[topic] = ev
    return ev


def wake(*topics: str) -> None:
    """Wake local workers waiting on any of the given topics."""
    bucket = _loop_events()
    if not bucket:
        return
    for topic in topics:
        if topic == "*":
            for ev in list(bucket.values()):
                ev.set()
            continue
        ev = bucket.get(topic)
        if ev is not None:
            ev.set()


def wake_after_commit(db, *topics: str) -> None:
    """Wake local workers only after the database session commits."""
    clean = tuple(dict.fromkeys(topic for topic in topics if topic))
    if not clean:
        return
    sync_session = getattr(db, "sync_session", None)
    if sync_session is None:
        wake(*clean)
        return
    pending = sync_session.info.get(_COMMIT_KEY)
    if pending is None:
        pending = set()
        sync_session.info[_COMMIT_KEY] = pending

        def _on_commit(session):
            queued = session.info.pop(_COMMIT_KEY, None)
            session.info.pop(_NOTIFY_KEY, None)
            if queued:
                wake(*queued)

        def _on_rollback(session):
            session.info.pop(_COMMIT_KEY, None)
            session.info.pop(_NOTIFY_KEY, None)

        event.listen(sync_session, "after_commit", _on_commit, once=True)
        event.listen(sync_session, "after_rollback", _on_rollback, once=True)
    pending.update(clean)


async def notify(db, *topics: str, pg: bool | None = None) -> None:
    """Register post-commit local wakeup and optional PostgreSQL NOTIFY."""
    clean = tuple(dict.fromkeys(topic for topic in topics if topic))
    if not clean:
        return
    wake_after_commit(db, *clean)
    if pg is None:
        from core.config import settings

        pg = settings.catalogue_worker_mode != "embedded"
    if not pg:
        return
    sync_session = getattr(db, "sync_session", None)
    bind = getattr(sync_session, "bind", None) if sync_session is not None else None
    if bind is None or getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
        return
    notified = sync_session.info.setdefault(_NOTIFY_KEY, set())
    fresh = [topic for topic in clean if topic not in notified]
    if not fresh:
        return
    for topic in fresh:
        await db.execute(text("SELECT pg_notify(:channel, :topic)"), {"channel": CHANNEL, "topic": topic})
        notified.add(topic)


class TopicWaiter:
    """Race-free waiter for one or more topics: call clear() before scanning."""

    def __init__(self, *topics: str):
        self.topics = tuple(dict.fromkeys(topics))

    def _events(self) -> list[asyncio.Event]:
        return [event_for(topic) for topic in self.topics]

    def clear(self) -> None:
        for ev in self._events():
            ev.clear()

    async def wait(self, timeout: float) -> bool:
        events = self._events()
        if not events:
            await asyncio.sleep(timeout)
            return False
        if len(events) == 1:
            try:
                await asyncio.wait_for(events[0].wait(), timeout=timeout)
                return True
            except TimeoutError:
                return False
        if any(ev.is_set() for ev in events):
            return True
        tasks = [asyncio.create_task(ev.wait()) for ev in events]
        try:
            done, pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return bool(done)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


@asynccontextmanager
async def attach_listener(connection):
    """Attach a PostgreSQL LISTEN handler to an existing AUTOCOMMIT connection."""
    raw = await connection.get_raw_connection()
    driver_conn = getattr(raw, "driver_connection", None)
    if driver_conn is None or not hasattr(driver_conn, "add_listener"):
        yield
        return

    def _on_notify(_conn, _pid, _channel, payload):
        if payload:
            wake(payload)

    await driver_conn.add_listener(CHANNEL, _on_notify)
    try:
        yield
    finally:
        try:
            await driver_conn.remove_listener(CHANNEL, _on_notify)
        except Exception:
            pass


async def listen_loop():
    """Maintain one lightweight LISTEN connection when catalogue_worker is external."""
    from core.config import settings

    engine = create_async_engine(
        settings.db_url,
        poolclass=NullPool,
        isolation_level="AUTOCOMMIT",
        connect_args={"timeout": 5, "server_settings": {"application_name": "anylist-work-listener"}},
    )
    ping = text("SELECT 1")
    try:
        while True:
            try:
                async with engine.connect() as conn:
                    async with attach_listener(conn):
                        while True:
                            await asyncio.sleep(LISTENER_KEEPALIVE)
                            async with asyncio.timeout(5):
                                await conn.scalar(ping)
            except asyncio.CancelledError:
                raise
            except (DBAPIError, OSError, TimeoutError):
                log.debug("Work notification listener reconnecting")
            await asyncio.sleep(5)
    finally:
        await engine.dispose()

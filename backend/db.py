import os
import time

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from core.config import settings
from core.fast_json import json_deserializer, json_serializer

# Ping pooled connections only after they have been idle for this many seconds.
# Eliminates an extra SELECT 1 round-trip on every active request checkout while
# keeping stale-socket recovery after idle periods or DB restarts.
_IDLE_PING_SECONDS = 60.0

_PROCESS_ROLE = os.getenv("ANYLIST_PROCESS_ROLE", "primary")
_READER_COUNT = int(os.getenv("ANYLIST_READER_COUNT", "0") or 0) or None
POOL_SIZE, POOL_OVERFLOW = settings.effective_database_pool(
    role=_PROCESS_ROLE,
    reader_count=_READER_COUNT,
)

engine = create_async_engine(
    settings.db_url,
    echo=False,
    pool_size=POOL_SIZE,
    max_overflow=POOL_OVERFLOW,
    pool_timeout=30,
    pool_recycle=1800,
    pool_pre_ping=False,
    json_serializer=json_serializer,
    json_deserializer=json_deserializer,
    # Keep SQL defaults consistent with Python's UTC timestamps. Naive
    # columns must store UTC even if the database server uses a local timezone.
    # Disable LLVM JIT on OLTP web connections so wide JSONB queries never pay 300-500ms JIT stalls.
    connect_args={"server_settings": {"timezone": "UTC", "jit": "off"}},
)


@event.listens_for(engine.sync_engine, "checkin")
def _record_pool_checkin(_dbapi_connection, connection_record):
    connection_record.info["last_checkin"] = time.monotonic()


@event.listens_for(engine.sync_engine, "checkout")
def _ping_stale_pool_connection(dbapi_connection, connection_record, _connection_proxy):
    last_checkin = connection_record.info.get("last_checkin")
    if last_checkin is None or (time.monotonic() - last_checkin) < _IDLE_PING_SECONDS:
        return
    try:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SELECT 1")
        finally:
            cursor.close()
    except Exception as exc:
        raise DisconnectionError("Idle pooled PostgreSQL connection failed health check") from exc


AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

class Base(DeclarativeBase):
    pass

async def get_db() -> AsyncSession:
    # JSON routes use function scope so independent background work starts
    # after the response's session has returned its connection to the pool.
    async with AsyncSessionLocal() as session:
        yield session

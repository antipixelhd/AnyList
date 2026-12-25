import time

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from core.config import settings

# Ping pooled connections only after they have been idle for this many seconds.
# Eliminates an extra SELECT 1 round-trip on every active request checkout while
# keeping stale-socket recovery after idle periods or DB restarts.
_IDLE_PING_SECONDS = 60.0

engine = create_async_engine(
    settings.db_url,
    echo=False,
    pool_size=settings.database_pool_size,
    max_overflow=settings.database_pool_overflow,
    pool_timeout=30,
    pool_recycle=1800,
    pool_pre_ping=False,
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

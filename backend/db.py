from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from core.config import settings

engine = create_async_engine(
    settings.db_url,
    echo=False,
    pool_size=settings.database_pool_size,
    max_overflow=settings.database_pool_overflow,
    pool_timeout=30,
    pool_recycle=1800,
    pool_pre_ping=True,
    # Keep SQL defaults consistent with Python's UTC timestamps. Naive
    # columns must store UTC even if the database server uses a local timezone.
    # Disable LLVM JIT on OLTP web connections so wide JSONB queries never pay 300-500ms JIT stalls.
    connect_args={"server_settings": {"timezone": "UTC", "jit": "off"}},
)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

class Base(DeclarativeBase):
    pass

async def get_db() -> AsyncSession:
    # JSON routes use function scope so independent background work starts
    # after the response's session has returned its connection to the pool.
    async with AsyncSessionLocal() as session:
        yield session

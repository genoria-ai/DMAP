"""Asynchronous database engine and session factory.

This shared data-access infrastructure is used by both `api_service` and
`agent_worker`.
"""

from typing import AsyncGenerator

from loguru import logger
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from infra.config import settings

engine = create_async_engine(
    settings.ASYNC_DB_URL,
    pool_size=5,
    max_overflow=5,
    pool_recycle=3600,
    pool_timeout=60,
    pool_pre_ping=True,
    echo=settings.DB_ECHO,
)

async_session = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield database sessions for FastAPI route dependency injection."""
    async with async_session() as session:
        try:
            yield session
            await session.commit()
        except Exception as e:
            logger.warning(f"Database session error: {type(e).__name__}: {e}")
            await session.rollback()
            raise


async def check_db_health() -> bool:
    """Check database health by executing `SELECT 1`."""
    from sqlalchemy import text

    try:
        async with async_session() as session:
            result = await session.execute(text("SELECT 1"))
            return result.scalar() == 1
    except Exception as exc:
        logger.warning(f"[health] DB check failed: {type(exc).__name__}: {exc}")
        return False

"""
Database Async Session Management Module.
Configures SQLAlchemy async engine and session factory.
"""

from collections.abc import AsyncGenerator

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException

from app.core.config import settings
from app.core.exceptions import BaseAppException
from app.core.logging import logger

#: Expected request outcomes (404, 401, LLM_NOT_CONFIGURED ...). The exception handlers log them
#: once at the right level; the session only rolls back.
EXPECTED_EXCEPTIONS = (BaseAppException, HTTPException)

engine = create_async_engine(settings.DATABASE_URL, echo=False, future=True)

AsyncSessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency yielding an async database session per request.
    Ensures sessions are closed cleanly after completion or error.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except EXPECTED_EXCEPTIONS:
            await session.rollback()
            raise
        except SQLAlchemyError:
            await session.rollback()
            logger.exception("Database session error")
            raise
        except Exception:
            await session.rollback()
            logger.exception("Unexpected error inside a database session; rolled back")
            raise

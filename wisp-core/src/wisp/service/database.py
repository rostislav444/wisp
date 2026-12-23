"""Database utilities for Supergraph services and monoliths.

Re-exports the single unified ``Base`` (with deterministic naming convention)
and lazy engine/session helpers from ``supergraph.service.db`` so all models
register on one shared ``Base.metadata``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from .db import (
    NAMING_CONVENTION,
    Base,
    close_engines,
    get_async_session_factory,
    get_engine,
)


def get_database_url() -> str:
    """Get database URL from environment."""
    return os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres",
    )


def get_session_maker():
    """Get or create async session maker."""
    return get_async_session_factory()


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async database session."""
    session_maker = get_session_maker()
    async with session_maker() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db() -> None:
    """Initialize database (create all tables on Base.metadata)."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def close_db() -> None:
    """Dispose database engines."""
    await close_engines()


__all__ = [
    "NAMING_CONVENTION",
    "Base",
    "get_database_url",
    "get_engine",
    "get_session_maker",
    "get_session",
    "init_db",
    "close_db",
]

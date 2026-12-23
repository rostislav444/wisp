"""Lazy async database session provider for IAM Playground endpoints."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_engine = None
_session_factory = None
_cached_url: str | None = None


def get_iam_database_url() -> str:
    """Resolve IAM database URL lazily from environment."""
    return (
        os.getenv("IAM_DATABASE_URL")
        or os.getenv("DATABASE_URL")
        or "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres"
    )


def get_iam_session_factory() -> async_sessionmaker[AsyncSession]:
    """Lazily create (or refresh on URL change) the async session maker."""
    global _engine, _session_factory, _cached_url
    url = get_iam_database_url()
    if _session_factory is None or _cached_url != url:
        _engine = create_async_engine(url)
        _session_factory = async_sessionmaker(
            _engine, class_=AsyncSession, expire_on_commit=False
        )
        _cached_url = url
    return _session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an AsyncSession for IAM endpoints."""
    factory = get_iam_session_factory()
    async with factory() as session:
        yield session

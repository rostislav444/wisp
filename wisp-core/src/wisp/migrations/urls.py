"""Database URL helpers for synchronous Alembic execution."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def is_sqlite_url(url: str) -> bool:
    """Return True if the SQLAlchemy URL targets SQLite."""
    return url.strip().lower().startswith("sqlite")


def to_sync_database_url(url: str) -> str:
    """Convert an async database URL to its synchronous Alembic equivalent."""
    if url.startswith("sqlite+aiosqlite://"):
        return url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    if url.startswith("postgresql+asyncpg://"):
        driver = _pick_postgres_sync_driver()
        return url.replace("postgresql+asyncpg://", f"postgresql+{driver}://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql://", 1)
    return url


def ensure_database_target(sync_url: str) -> None:
    """Ensure SQLite parent directory exists or PostgreSQL database is created."""
    if is_sqlite_url(sync_url):
        _ensure_sqlite_dir(sync_url)
        return
    _ensure_postgres_database(sync_url)


def _pick_postgres_sync_driver() -> str:
    if importlib.util.find_spec("psycopg") is not None:
        return "psycopg"
    if importlib.util.find_spec("psycopg2") is not None:
        return "psycopg2"
    return "psycopg2"


def _ensure_sqlite_dir(sync_url: str) -> None:
    parsed = make_url(sync_url)
    db_path = parsed.database
    if not db_path or db_path == ":memory:":
        return
    Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def _ensure_postgres_database(sync_url: str) -> None:
    parsed = make_url(sync_url)
    if not parsed.drivername.startswith("postgresql") or not parsed.database:
        return
    admin_url = parsed.set(database="postgres")
    engine = create_engine(admin_url)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": parsed.database},
            ).scalar()
            if not exists:
                safe_name = parsed.database.replace('"', '""')
                conn.execute(text(f'CREATE DATABASE "{safe_name}"'))
    finally:
        engine.dispose()

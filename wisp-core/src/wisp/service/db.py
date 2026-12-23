"""Dual-mode database factory for Supergraph services.

Один и той же service-код работает в двух режимах, вибір через env
``SUPERGRAPH_MODE``:

* ``distributed`` (default) — класика: кожен сервіс = свій процес, своя БД,
  своя ``DATABASE_URL``. Поведінка байт-в-байт як історичний per-service
  ``settings/db/db_config.py``.
* ``monolith`` — всі сервіси в одному процесі на ОДНІЙ БД. `Base` тут —
  єдиний спільний об'єкт на весь процес, тому моделі всіх сервісів
  реєструються в одній ``Base.metadata`` → один ``create_all`` будує всю схему.

Сервіс НЕ знає, в якому режимі працює: його ``db_config.py`` просто
ре-експортує символи звідси. Перемикання режиму = зміна env, без правок коду.

Контракт (те, що історично віддавав db_config.py):
    engine, sync_engine, async_session_factory, SessionLocal,
    Base, BaseModel, get_session, sync_session
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator

from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, create_engine, func
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, declared_attr, sessionmaker

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _mode() -> str:
    return (os.getenv("WISP_MODE") or os.getenv("SUPERGRAPH_MODE") or "distributed").strip().lower()


def is_monolith() -> bool:
    return _mode() == "monolith"


# ─────────────────────────────────────────────────────────────────────────────
# Base — спільний для monolith, «свій» (але з того ж класу) для distributed.
#
# У monolith КРИТИЧНО, щоб усі сервіси отримували ОДИН і той самий об'єкт Base,
# інакше моделі осядуть у різних metadata і `create_all` не збере всю схему.
# Оскільки supergraph — єдиний встановлений пакет, модульний singleton нижче
# і є цим одним об'єктом на весь процес.
# ─────────────────────────────────────────────────────────────────────────────
class Base(DeclarativeBase):
    """Shared declarative base with deterministic constraint naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class BaseModel(Base):
    """Базова модель зі спільними полями (id, is_active, timestamps).

    ``__tablename__`` виводиться з імені класу — тому імена класів МАЮТЬ бути
    глобально унікальні (інваріант supergraph). У monolith це стає жорстким:
    колізія імені класу = колізія імені таблиці в одній схемі.
    """

    __abstract__ = True

    @declared_attr
    def __tablename__(cls):  # noqa: N805
        return cls.__name__.lower()

    id = Column(Integer, primary_key=True, index=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}(id={self.id})>"


class TenantScopedMixin:
    """Міксин tenant-скоупу (канон: `_docs/platform/company-tenancy.md`).

    Додає `tenant_id` — КОМЕРЦІЙНОГО власника рядка (сутність Tenant у company-
    сервісі: хто платить за платформу і володіє юрлицями). НЕ замінює
    `company_id` (бух-скоуп, межа юрлиць — священна). Ставиться ВИБІРКОВО:
    гроші/документи/приватне — ТАК; мостові сутності (Person/Vehicle/
    Relationship) — НІ. Заповнюється автоматично мутаційним хуком gateway
    (див. api/router.py::_authorize_mutation) з принципала.
    """
    tenant_id = Column(Integer, nullable=True, index=True)


# ─────────────────────────────────────────────────────────────────────────────
# Engine / sessions — ліниво, з ``DATABASE_URL``.
#
# У обох режимах engine береться з ``DATABASE_URL``. Різниця лише в тому, що в
# monolith усі сервіси в одному процесі бачать один і той самий env, тому й
# engine фактично один; у distributed кожен процес має свій ``DATABASE_URL``.
# Ліниве створення — щоб import модуля не вимагав живої БД (потрібно для
# `create_all`-bootstrap і для тестів).
# ─────────────────────────────────────────────────────────────────────────────
_engine = None
_engine_url: str | None = None
_sync_engine = None
_sync_engine_url: str | None = None
_async_session_factory = None
_sync_session_factory = None


def _database_url() -> str:
    return os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres",
    )


def _to_sync_url(url: str) -> str:
    if url.startswith("sqlite+aiosqlite://"):
        return url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql://", 1)
    return url


def _echo() -> bool:
    return os.getenv("SQL_ECHO", "").lower() == "true"


def get_engine():
    """Async engine (lazy singleton; refreshes if DATABASE_URL changes)."""
    global _engine, _engine_url, _async_session_factory
    url = _database_url()
    if _engine is None or _engine_url != url:
        kwargs: dict = {"echo": _echo()}
        if not url.startswith("sqlite"):
            kwargs.update(pool_pre_ping=True, pool_recycle=300)
        _engine = create_async_engine(url, **kwargs)
        _engine_url = url
        _async_session_factory = None
    return _engine


def get_sync_engine():
    """Sync engine for migrations, create_all, and CLI commands."""
    global _sync_engine, _sync_engine_url, _sync_session_factory
    sync_url = _to_sync_url(_database_url())
    if _sync_engine is None or _sync_engine_url != sync_url:
        kwargs: dict = {"echo": _echo()}
        if not sync_url.startswith("sqlite"):
            kwargs.update(pool_pre_ping=True, pool_recycle=300)
        _sync_engine = create_engine(sync_url, **kwargs)
        _sync_engine_url = sync_url
        _sync_session_factory = None
    return _sync_engine


def get_async_session_factory():
    global _async_session_factory
    engine_obj = get_engine()
    if _async_session_factory is None:
        _async_session_factory = async_sessionmaker(
            engine_obj, class_=AsyncSession, expire_on_commit=False
        )
    return _async_session_factory


def get_sync_session_factory():
    global _sync_session_factory
    engine_obj = get_sync_engine()
    if _sync_session_factory is None:
        _sync_session_factory = sessionmaker(
            autocommit=False, autoflush=False, bind=engine_obj
        )
    return _sync_session_factory


async def close_engines() -> None:
    """Dispose cached async and sync engines (for clean shutdown and tests)."""
    global _engine, _engine_url, _sync_engine, _sync_engine_url
    global _async_session_factory, _sync_session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _engine_url = None
    if _sync_engine is not None:
        _sync_engine.dispose()
        _sync_engine = None
        _sync_engine_url = None
    _async_session_factory = None
    _sync_session_factory = None


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI-залежність: async-сесія."""
    async with get_async_session_factory()() as session:
        yield session


def sync_session():
    """Синхронна сесія (seed / manage-команди)."""
    return get_sync_session_factory()()


class _LazyProxy:
    """Проксі, що відкладає створення engine/session-factory до першого доступу.

    db_config.py історично експортував МОДУЛЬНІ об'єкти ``engine`` /
    ``SessionLocal`` (не функції). Щоб не змінювати сотні імпортів і не
    вимагати живу БД на момент import — віддаємо проксі, який матеріалізує
    справжній об'єкт лениво при першому зверненні до атрибута.
    """

    __slots__ = ("_factory", "_obj")

    def __init__(self, factory):
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_obj", None)

    def _resolve(self):
        obj = object.__getattribute__(self, "_obj")
        if obj is None:
            obj = object.__getattribute__(self, "_factory")()
            object.__setattr__(self, "_obj", obj)
        return obj

    def __getattr__(self, name):
        return getattr(self._resolve(), name)

    def __call__(self, *args, **kwargs):
        return self._resolve()(*args, **kwargs)


# Модульні «об'єкти» для зворотної сумісності зі старим db_config API.
engine = _LazyProxy(get_engine)
sync_engine = _LazyProxy(get_sync_engine)
async_session_factory = _LazyProxy(get_async_session_factory)
SessionLocal = _LazyProxy(get_sync_session_factory)


__all__ = [
    "NAMING_CONVENTION",
    "Base",
    "BaseModel",
    "TenantScopedMixin",
    "engine",
    "sync_engine",
    "async_session_factory",
    "SessionLocal",
    "get_session",
    "sync_session",
    "get_engine",
    "get_sync_engine",
    "close_engines",
    "is_monolith",
]

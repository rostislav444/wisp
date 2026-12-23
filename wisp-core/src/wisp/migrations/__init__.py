"""Built-in Alembic migration engine for Supergraph monoliths and services."""

from __future__ import annotations

from ..service.db import NAMING_CONVENTION
from .discovery import MigrationDiscoveryError, discover_models
from .engine import (
    DriftReport,
    MigrationConfig,
    MigrationEngine,
    MigrationError,
    MigrationStatus,
)
from .env_runner import (
    build_context_kwargs,
    compare_type_hook,
    ensure_migrations_dir,
    run_migrations_env,
)
from .urls import ensure_database_target, is_sqlite_url, to_sync_database_url

__all__ = [
    "NAMING_CONVENTION",
    "MigrationConfig",
    "MigrationEngine",
    "MigrationError",
    "MigrationStatus",
    "DriftReport",
    "MigrationDiscoveryError",
    "discover_models",
    "to_sync_database_url",
    "is_sqlite_url",
    "ensure_database_target",
    "ensure_migrations_dir",
    "run_migrations_env",
    "build_context_kwargs",
    "compare_type_hook",
]

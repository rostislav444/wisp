"""CLI handlers for built-in Alembic migration commands."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from ..migrations import MigrationConfig, MigrationEngine, MigrationError
from .config import load_config


def register_migration_commands(subparsers: argparse._SubParsersAction) -> None:
    """Register makemigrations, migrate, downgrade, showmigrations, check-migrations."""
    mk = subparsers.add_parser("makemigrations", help="Autogenerate a new database migration")
    mk.add_argument("-m", "--message", default="auto", help="Revision message")
    mk.add_argument("--empty", action="store_true", help="Create an empty revision without autogenerate")
    _add_common_migration_args(mk)

    up = subparsers.add_parser("migrate", help="Apply database migrations")
    up.add_argument("revision", nargs="?", default="head", help="Target revision (default: head)")
    up.add_argument("--sql", action="store_true", help="Print SQL instead of executing")
    _add_common_migration_args(up)

    down = subparsers.add_parser("downgrade", help="Revert database migrations")
    down.add_argument("revision", nargs="?", default="-1", help="Target revision (default: -1)")
    down.add_argument("--sql", action="store_true", help="Print SQL instead of executing")
    _add_common_migration_args(down)

    show = subparsers.add_parser("showmigrations", help="Show migration revision history and status")
    _add_common_migration_args(show)

    chk = subparsers.add_parser("check-migrations", help="Detect schema drift or pending migrations (exit 1 on diff)")
    _add_common_migration_args(chk)


def get_migration_command_handlers() -> dict[str, object]:
    """Return command name -> callable dispatch table."""
    return {
        "makemigrations": cmd_makemigrations,
        "migrate": cmd_migrate,
        "downgrade": cmd_downgrade,
        "showmigrations": cmd_showmigrations,
        "check-migrations": cmd_check_migrations,
    }


def cmd_makemigrations(args: argparse.Namespace) -> int:
    """Generate a new Alembic migration from SQLAlchemy models."""
    engine = _build_engine(args)
    try:
        path = engine.makemigrations(
            message=args.message,
            autogenerate=not args.empty,
            empty=args.empty,
        )
    except MigrationError as exc:
        print(f"Error: {exc}")
        return 1

    if path is None:
        print("No schema changes detected.")
        return 0
    print(f"Created migration: {path}")
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    """Apply pending migrations up to the requested revision."""
    engine = _build_engine(args)
    try:
        applied = engine.migrate(revision=args.revision, sql=args.sql)
    except Exception as exc:
        print(f"Error applying migrations: {exc}")
        return 1

    if not args.sql:
        label = ", ".join(applied) if applied else "already up to date"
        print(f"Migrations applied: {label}")
    return 0


def cmd_downgrade(args: argparse.Namespace) -> int:
    """Downgrade database to the requested revision."""
    engine = _build_engine(args)
    try:
        current = engine.downgrade(revision=args.revision, sql=args.sql)
    except Exception as exc:
        print(f"Error downgrading migrations: {exc}")
        return 1

    if not args.sql:
        label = ", ".join(current) if current else "base"
        print(f"Database now at: {label}")
    return 0


def cmd_showmigrations(args: argparse.Namespace) -> int:
    """Display migration revisions and their applied state."""
    engine = _build_engine(args)
    statuses = engine.showmigrations()
    if not statuses:
        print("No migrations found.")
        return 0
    for st in statuses:
        mark = "X" if st.applied else " "
        head = " (head)" if st.is_head else ""
        print(f" [{mark}] {st.revision}{head} - {st.message}")
    return 0


def cmd_check_migrations(args: argparse.Namespace) -> int:
    """Verify DB has zero pending revisions and zero metadata drift."""
    engine = _build_engine(args)
    report = engine.check_migrations()
    print(report.format_summary())
    return 0 if report.ok else 1


def _add_common_migration_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--database-url", dest="database_url", help="Override DATABASE_URL")
    parser.add_argument("--migrations-dir", dest="migrations_dir", help="Path to migrations directory")
    parser.add_argument("--service", dest="service", help="Target a single service (distributed mode)")
    parser.add_argument("--models", dest="models", help="Comma-separated model module paths")


def _build_engine(args: argparse.Namespace) -> MigrationEngine:
    cwd = Path.cwd()
    cfg = load_config(cwd / "supergraph.yaml")
    service = getattr(args, "service", None)

    database_url = _resolve_database_url(args, cfg, service)
    migrations_dir = _resolve_migrations_dir(args, cfg, service, cwd)
    model_modules = _resolve_model_modules(args)

    return MigrationEngine(
        MigrationConfig(
            database_url=database_url,
            migrations_dir=migrations_dir,
            project_root=cwd,
            model_modules=model_modules,
            service=service,
        )
    )


def _resolve_database_url(args: argparse.Namespace, cfg, service: str | None) -> str:
    if getattr(args, "database_url", None):
        return args.database_url
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        return env_url
    if cfg is not None:
        if service and service in cfg.services and cfg.services[service].database:
            pg = cfg.postgres
            db_name = cfg.services[service].database
            return f"postgresql+asyncpg://{pg.user}:{pg.password}@{pg.host}:{pg.port}/{db_name}"
        if getattr(cfg, "database_url", None):
            return cfg.database_url
    return "sqlite+aiosqlite:///./app.db"


def _resolve_migrations_dir(
    args: argparse.Namespace,
    cfg,
    service: str | None,
    cwd: Path,
) -> Path:
    if getattr(args, "migrations_dir", None):
        return Path(args.migrations_dir)
    if service:
        return cwd / "services" / service / "migrations"
    if cfg is not None and getattr(cfg, "migrations_dir", None):
        return cwd / cfg.migrations_dir
    return cwd / "migrations"


def _resolve_model_modules(args: argparse.Namespace) -> tuple[str, ...]:
    raw = getattr(args, "models", None)
    if not raw:
        return ()
    return tuple(m.strip() for m in raw.split(",") if m.strip())

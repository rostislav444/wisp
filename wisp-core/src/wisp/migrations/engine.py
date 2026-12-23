"""Programmatic Alembic migration engine for Supergraph monoliths and services."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, create_engine, pool

from ..service.db import Base
from .discovery import discover_models
from .env_runner import build_context_kwargs, ensure_migrations_dir
from .urls import ensure_database_target, to_sync_database_url


class MigrationError(RuntimeError):
    """Raised when a migration command violates safety invariants."""


@dataclass(frozen=True)
class MigrationConfig:
    """Configuration for a MigrationEngine instance."""

    database_url: str
    migrations_dir: Path = Path("migrations")
    project_root: Path | None = None
    target_metadata: MetaData | None = None
    model_modules: tuple[str, ...] = ()
    domains_dir: Path | None = None
    services_dir: Path | None = None
    service: str | None = None
    compare_type: bool = True
    compare_server_default: bool = True
    version_table: str = "alembic_version"


@dataclass(frozen=True)
class MigrationStatus:
    """Status entry for one Alembic revision."""

    revision: str
    down_revision: str | tuple[str, ...] | None
    message: str
    applied: bool
    is_head: bool
    path: Path | None = None


@dataclass(frozen=True)
class DriftReport:
    """Result of comparing live database schema against target metadata."""

    has_drift: bool
    diffs: list[Any] = field(default_factory=list)
    pending_revisions: list[str] = field(default_factory=list)
    current_revisions: list[str] = field(default_factory=list)
    head_revisions: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True only when DB is at head AND matches SQLAlchemy metadata with 0 diffs."""
        return not self.has_drift and not self.pending_revisions

    def format_summary(self) -> str:
        """Render a concise human-readable drift summary."""
        if self.ok:
            heads = ", ".join(self.head_revisions) or "base"
            return f"OK: database is up to date ({heads}) with 0 schema diffs."
        lines: list[str] = []
        if self.pending_revisions:
            lines.append(f"Pending unapplied revisions: {', '.join(self.pending_revisions)}")
        if self.diffs:
            lines.append(f"Detected {len(self.diffs)} schema drift item(s):")
            for diff in self.diffs:
                lines.append(f"  - {diff}")
        return "\n".join(lines)


class MigrationEngine:
    """Unified Alembic migration controller for monolith and distributed projects."""

    def __init__(self, config: MigrationConfig):
        self.config = config
        self.sync_url = to_sync_database_url(config.database_url)
        self.migrations_dir = Path(config.migrations_dir).resolve()

    def init(self) -> Path:
        """Ensure migrations directory and minimal core-backed env.py exist."""
        return ensure_migrations_dir(self.migrations_dir)

    def discover(self) -> list[str]:
        """Auto-discover and import SQLAlchemy models for this engine's scope."""
        return discover_models(
            model_modules=self.config.model_modules,
            project_root=self.config.project_root,
            domains_dir=self.config.domains_dir,
            services_dir=self.config.services_dir,
            service=self.config.service,
        )

    def makemigrations(
        self,
        message: str = "auto",
        *,
        autogenerate: bool = True,
        empty: bool = False,
        discover: bool = True,
    ) -> Path | None:
        """Generate a new Alembic migration revision.

        Returns ``None`` when ``autogenerate=True`` (and ``empty=False``) finds
        zero schema differences so no-op revisions are never created.
        """
        self.init()
        ensure_database_target(self.sync_url)
        if discover:
            self.discover()

        if autogenerate and not empty:
            report = self.check_migrations(discover=False)
            if report.pending_revisions:
                raise MigrationError(
                    "Target database is not up to date "
                    f"(pending: {', '.join(report.pending_revisions)}). "
                    "Run 'migrate' before 'makemigrations'."
                )
            if not report.has_drift:
                return None

        alembic_cfg = self._build_alembic_config()
        script = command.revision(
            alembic_cfg,
            message=message,
            autogenerate=autogenerate and not empty,
        )
        if script is None:
            return None
        if isinstance(script, list):
            script = script[0] if script else None
        return Path(script.path) if script and getattr(script, "path", None) else None

    def migrate(
        self,
        revision: str = "head",
        *,
        sql: bool = False,
        discover: bool = True,
    ) -> list[str]:
        """Apply migrations up to ``revision`` (default: ``head``)."""
        self.init()
        ensure_database_target(self.sync_url)
        if discover:
            self.discover()

        before = set(self._current_revisions())
        alembic_cfg = self._build_alembic_config()
        command.upgrade(alembic_cfg, revision, sql=sql)
        if sql:
            return []
        after = self._current_revisions()
        return [r for r in after if r not in before] or after

    def downgrade(
        self,
        revision: str = "-1",
        *,
        sql: bool = False,
        discover: bool = True,
    ) -> list[str]:
        """Roll back migrations to ``revision`` (default: ``-1``)."""
        self.init()
        if discover:
            self.discover()

        alembic_cfg = self._build_alembic_config()
        command.downgrade(alembic_cfg, revision, sql=sql)
        return [] if sql else self._current_revisions()

    def showmigrations(self) -> list[MigrationStatus]:
        """Return ordered revision history annotated with applied/head status."""
        self.init()
        script_dir = ScriptDirectory.from_config(self._build_alembic_config())
        heads = set(script_dir.get_heads())
        applied = self._applied_revision_set(script_dir)

        ordered = list(reversed(list(script_dir.walk_revisions("base", "heads"))))
        return [
            MigrationStatus(
                revision=rev.revision,
                down_revision=rev.down_revision,
                message=rev.doc or "",
                applied=rev.revision in applied,
                is_head=rev.revision in heads,
                path=Path(rev.path) if rev.path else None,
            )
            for rev in ordered
        ]

    def check_migrations(self, *, discover: bool = True) -> DriftReport:
        """Compare live DB schema vs SQLAlchemy metadata and pending revisions."""
        self.init()
        ensure_database_target(self.sync_url)
        if discover:
            self.discover()

        alembic_cfg = self._build_alembic_config()
        script_dir = ScriptDirectory.from_config(alembic_cfg)
        head_revs = list(script_dir.get_heads())
        applied_set = self._applied_revision_set(script_dir)
        current_revs = self._current_revisions()
        pending = [
            rev.revision
            for rev in reversed(list(script_dir.walk_revisions("base", "heads")))
            if rev.revision not in applied_set
        ]

        diffs = self._compute_metadata_diffs()
        return DriftReport(
            has_drift=bool(diffs),
            diffs=diffs,
            pending_revisions=pending,
            current_revisions=current_revs,
            head_revisions=head_revs,
        )

    def _target_metadata(self) -> MetaData:
        return self.config.target_metadata if self.config.target_metadata is not None else Base.metadata

    def _build_alembic_config(self) -> Config:
        cfg = Config()
        cfg.set_main_option("script_location", str(self.migrations_dir))
        cfg.set_main_option("sqlalchemy.url", self.sync_url)
        cfg.attributes["target_metadata"] = self._target_metadata()
        cfg.attributes["compare_type"] = self.config.compare_type
        cfg.attributes["compare_server_default"] = self.config.compare_server_default
        cfg.attributes["version_table"] = self.config.version_table
        return cfg

    def _current_revisions(self) -> list[str]:
        engine = create_engine(self.sync_url, poolclass=pool.NullPool)
        try:
            with engine.connect() as conn:
                ctx = MigrationContext.configure(
                    conn, opts={"version_table": self.config.version_table}
                )
                return list(ctx.get_current_heads())
        finally:
            engine.dispose()

    def _applied_revision_set(self, script_dir: ScriptDirectory) -> set[str]:
        current = self._current_revisions()
        if not current:
            return set()
        applied: set[str] = set()
        for rev in script_dir.iterate_revisions(current, "base"):
            applied.add(rev.revision)
        return applied

    def _compute_metadata_diffs(self) -> list[Any]:
        target_metadata = self._target_metadata()
        opts = build_context_kwargs(
            target_metadata=target_metadata,
            url=self.sync_url,
            compare_type=self.config.compare_type,
            compare_server_default=self.config.compare_server_default,
            version_table=self.config.version_table,
        )
        opts.pop("target_metadata", None)
        engine = create_engine(self.sync_url, poolclass=pool.NullPool)
        try:
            with engine.connect() as conn:
                mc = MigrationContext.configure(conn, opts=opts)
                return list(compare_metadata(mc, target_metadata))
        finally:
            engine.dispose()

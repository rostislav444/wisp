"""Core Alembic environment runner and thin script templates."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy import MetaData, engine_from_config, pool

from ..service.db import Base
from .urls import is_sqlite_url

_ENV_PY_TEMPLATE = '''"""Alembic environment powered by supergraph.migrations."""

from alembic import context
from supergraph.migrations.env_runner import run_migrations_env

run_migrations_env(context, context.config)
'''

_SCRIPT_MAKO_TEMPLATE = '''"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision: str = ${repr(up_revision)}
down_revision: Union[str, Sequence[str], None] = ${repr(down_revision)}
branch_labels: Union[str, Sequence[str], None] = ${repr(branch_labels)}
depends_on: Union[str, Sequence[str], None] = ${repr(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
'''


def ensure_migrations_dir(migrations_dir: Path) -> Path:
    """Create minimal Alembic directory delegating all logic to supergraph.migrations."""
    versions_dir = migrations_dir / "versions"
    versions_dir.mkdir(parents=True, exist_ok=True)

    env_path = migrations_dir / "env.py"
    if not env_path.exists():
        env_path.write_text(_ENV_PY_TEMPLATE, encoding="utf-8")

    mako_path = migrations_dir / "script.py.mako"
    if not mako_path.exists():
        mako_path.write_text(_SCRIPT_MAKO_TEMPLATE, encoding="utf-8")

    return migrations_dir


def compare_type_hook(
    context,
    inspected_column,
    metadata_column,
    inspected_type,
    metadata_type,
) -> bool | None:
    """Enhanced type comparison supporting Enum value changes on PG and SQLite."""
    if isinstance(metadata_type, sa.Enum):
        if isinstance(inspected_type, sa.Enum):
            return tuple(inspected_type.enums) != tuple(metadata_type.enums)
        if not isinstance(inspected_type, sa.String):
            return True
        if context.dialect.name == "sqlite":
            check_diff = _sqlite_enum_check_differs(
                context.connection, inspected_column, metadata_type
            )
            if check_diff is not None:
                return check_diff
        return None
    return None


def build_context_kwargs(
    *,
    target_metadata: MetaData,
    url: str,
    compare_type: bool = True,
    compare_server_default: bool = True,
    version_table: str = "alembic_version",
) -> dict[str, Any]:
    """Build standardized Alembic EnvironmentContext/MigrationContext options."""
    return {
        "target_metadata": target_metadata,
        "compare_type": compare_type_hook if compare_type else False,
        "compare_server_default": compare_server_default,
        "render_as_batch": is_sqlite_url(url),
        "version_table": version_table,
        "include_object": _include_object(version_table),
        "render_item": _render_item,
    }


def run_migrations_env(context, config) -> None:
    """Execute Alembic migrations (offline or online) with unified core settings."""
    target_metadata = config.attributes.get("target_metadata") or Base.metadata
    url = config.get_main_option("sqlalchemy.url") or ""
    compare_type = config.attributes.get("compare_type", True)
    compare_server_default = config.attributes.get("compare_server_default", True)
    version_table = config.attributes.get("version_table", "alembic_version")

    ctx_kwargs = build_context_kwargs(
        target_metadata=target_metadata,
        url=url,
        compare_type=compare_type,
        compare_server_default=compare_server_default,
        version_table=version_table,
    )

    if context.is_offline_mode():
        context.configure(url=url, literal_binds=True, **ctx_kwargs)
        with context.begin_transaction():
            context.run_migrations()
        return

    existing_conn = config.attributes.get("connection")
    if existing_conn is not None:
        context.configure(connection=existing_conn, **ctx_kwargs)
        with context.begin_transaction():
            context.run_migrations()
        return

    connectable = engine_from_config(
        {"sqlalchemy.url": url},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    try:
        with connectable.connect() as connection:
            context.configure(connection=connection, **ctx_kwargs)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


def _include_object(version_table: str):
    def _filter(obj, name, type_, reflected, compare_to):
        if type_ == "table" and name == version_table:
            return False
        return True

    return _filter


def _render_item(type_: str, obj: Any, autogen_context) -> str | bool:
    if type_ == "type" and isinstance(obj, sa.Enum):
        enums = ", ".join(repr(v) for v in obj.enums)
        parts = [enums] if enums else []
        if obj.name:
            parts.append(f"name={obj.name!r}")
        if not obj.native_enum:
            parts.append("native_enum=False")
        if getattr(obj, "create_constraint", False):
            parts.append("create_constraint=True")
        return f"sa.Enum({', '.join(parts)})"
    return False


def _sqlite_enum_check_differs(connection, inspected_column, metadata_type: sa.Enum) -> bool | None:
    if connection is None or inspected_column is None:
        return None
    table = getattr(inspected_column, "table", None)
    if table is None:
        return None
    insp = sa.inspect(connection)
    col_name = inspected_column.name
    for ck in insp.get_check_constraints(table.name):
        sqltext = ck.get("sqltext") or ""
        if col_name not in sqltext or "IN" not in sqltext.upper():
            continue
        found = tuple(re.findall(r"'([^']*)'", sqltext))
        if found:
            return set(found) != set(metadata_type.enums)
    return None

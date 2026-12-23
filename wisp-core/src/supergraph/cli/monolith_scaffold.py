"""Monolith project initialization and domain scaffolding helpers."""

from __future__ import annotations

import re
from pathlib import Path

from ..migrations import MigrationConfig, MigrationEngine
from .config import SupergraphConfig


def init_monolith_project(
    project_name: str,
    *,
    root: Path | None = None,
    force: bool = False,
    database_url: str = "sqlite+aiosqlite:///./app.db",
    graph_prefix: str = "",
) -> SupergraphConfig:
    """Initialize a monolith-first Supergraph workspace."""
    base = (root or Path.cwd()).resolve()
    config_path = base / "supergraph.yaml"
    if config_path.exists() and not force:
        raise FileExistsError(f"{config_path} already exists. Use --force to overwrite.")

    config = SupergraphConfig(
        version=1,
        project=project_name,
        mode="monolith",
        app="app:app",
        host="0.0.0.0",
        port=8000,
        database_url=database_url,
        migrations_dir="migrations",
        graph_prefix=graph_prefix,
        domains=[],
    )
    config.save(config_path)

    domains_dir = base / "domains"
    domains_dir.mkdir(parents=True, exist_ok=True)
    _write_if_missing(domains_dir / "__init__.py", '"""Domain modules."""\n', force=force)
    _write_if_missing(base / "app.py", _render_app_py(project_name), force=force)
    _write_if_missing(
        base / ".env.example",
        f"DATABASE_URL={database_url}\nSUPERGRAPH_MODE=monolith\n",
        force=force,
    )

    MigrationEngine(
        MigrationConfig(
            database_url=database_url,
            migrations_dir=base / "migrations",
            project_root=base,
        )
    ).init()
    return config


def init_distributed_project(
    project_name: str,
    *,
    root: Path | None = None,
    force: bool = False,
) -> SupergraphConfig:
    """Initialize a distributed microservices Supergraph workspace."""
    base = (root or Path.cwd()).resolve()
    config_path = base / "supergraph.yaml"
    if config_path.exists() and not force:
        raise FileExistsError(f"{config_path} already exists. Use --force to overwrite.")

    config = SupergraphConfig(version=1, project=project_name, mode="distributed")
    config.save(config_path)
    (base / "services").mkdir(parents=True, exist_ok=True)
    (base / "gateway").mkdir(parents=True, exist_ok=True)
    return config


def add_domain_scaffold(
    config: SupergraphConfig,
    name: str,
    *,
    root: Path | None = None,
    entities: list[str] | None = None,
    force: bool = False,
) -> Path:
    """Scaffold a clean monolith domain module under ``domains/<name>/``."""
    _validate_domain_name(name)
    base = (root or Path.cwd()).resolve()
    domains_dir = base / "domains"
    domains_dir.mkdir(parents=True, exist_ok=True)
    _write_if_missing(domains_dir / "__init__.py", '"""Domain modules."""\n', force=False)

    domain_dir = domains_dir / name
    if domain_dir.exists() and not force:
        raise FileExistsError(f"Domain '{name}' already exists at {domain_dir}")
    domain_dir.mkdir(parents=True, exist_ok=True)

    entity_names = [_to_pascal(e.strip()) for e in (entities or [name]) if e.strip()]
    if not entity_names:
        entity_names = [_to_pascal(name)]

    (domain_dir / "__init__.py").write_text(f'"""Domain: {name}."""\n', encoding="utf-8")
    (domain_dir / "models.py").write_text(_render_models_py(name, entity_names), encoding="utf-8")
    (domain_dir / "viewsets.py").write_text(_render_viewsets_py(entity_names), encoding="utf-8")
    (domain_dir / "workflows.py").write_text(_render_workflows_py(name), encoding="utf-8")
    (domain_dir / "signals.py").write_text(_render_signals_py(name), encoding="utf-8")
    (domain_dir / "router.py").write_text(_render_router_py(name), encoding="utf-8")

    config.add_domain(name)
    config.save(base / "supergraph.yaml")
    return domain_dir


def _validate_domain_name(name: str) -> None:
    if not name or not re.match(r"^[a-z][a-z0-9_]*$", name):
        raise ValueError(
            f"Invalid domain name '{name}'. Use snake_case starting with a letter."
        )


def _to_pascal(raw: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[^a-zA-Z0-9]+", raw) if part)


def _to_snake(raw: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", raw)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _write_if_missing(path: Path, content: str, *, force: bool) -> None:
    if force or not path.exists():
        path.write_text(content, encoding="utf-8")


def _render_app_py(project_name: str) -> str:
    title = _to_pascal(project_name) or "Supergraph"
    return f'''"""Monolith ASGI entrypoint for {project_name}."""

from __future__ import annotations

import os
from pathlib import Path

from supergraph import create_monolith_app, domain_from_package
from supergraph.cli.config import load_config


def build_app():
    cfg = load_config(Path(__file__).resolve().parent / "supergraph.yaml")
    domain_names = list(cfg.domains) if cfg else []
    domains = [domain_from_package(name, f"domains.{{name}}") for name in domain_names]
    database_url = os.getenv("DATABASE_URL") or (
        cfg.database_url if cfg else "sqlite+aiosqlite:///./app.db"
    )
    return create_monolith_app(
        domains=domains,
        title="{title}",
        database_url=database_url,
        graph_prefix=cfg.graph_prefix if cfg else "",
        playground=True,
    )


app = build_app()
'''


def _render_models_py(domain_name: str, entity_names: list[str]) -> str:
    blocks = [
        f'"""SQLAlchemy models for the {domain_name} domain."""',
        "",
        "import sqlalchemy as sa",
        "from supergraph import Base",
        "",
    ]
    for entity in entity_names:
        table = f"{domain_name}_{_to_snake(entity)}"
        blocks.extend([
            "",
            f"class {entity}(Base):",
            f'    __tablename__ = "{table}"',
            "",
            "    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)",
            "    name = sa.Column(sa.String(160), nullable=False)",
            "    is_active = sa.Column(sa.Boolean, nullable=False, default=True)",
        ])
    blocks.append("")
    return "\n".join(blocks)


def _render_viewsets_py(entity_names: list[str]) -> str:
    imports = ", ".join(entity_names)
    blocks = [
        '"""Supergraph ViewSets for this domain."""',
        "",
        "from supergraph import ModelViewSet",
        f"from .models import {imports}",
        "",
    ]
    for entity in entity_names:
        blocks.extend([
            "",
            f"class {entity}ViewSet(ModelViewSet):",
            f"    model = {entity}",
        ])
    blocks.append("")
    return "\n".join(blocks)


def _render_workflows_py(domain_name: str) -> str:
    cls_name = f"{_to_pascal(domain_name)}PingWorkflow"
    return f'''"""Transactional workflows for the {domain_name} domain."""

from pydantic import BaseModel
from supergraph import Workflow


class {cls_name}Input(BaseModel):
    note: str = "ping"


class {cls_name}Output(BaseModel):
    ok: bool
    echo: str


class {cls_name}(Workflow):
    name = "{domain_name}.ping"
    description = "Health/example workflow for {domain_name}"
    input_schema = {cls_name}Input
    output_schema = {cls_name}Output

    async def execute(self, input: {cls_name}Input, session) -> {cls_name}Output:
        return {cls_name}Output(ok=True, echo=input.note)
'''


def _render_signals_py(domain_name: str) -> str:
    return f'''"""Event signal handlers for the {domain_name} domain."""

from supergraph import on_event


@on_event("{domain_name}.created")
async def on_{domain_name}_created(data: dict, session) -> None:
    return None
'''


def _render_router_py(domain_name: str) -> str:
    return f'''"""Custom FastAPI REST routes for the {domain_name} domain."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/{domain_name}", tags=["{domain_name}"])


@router.get("/status")
async def {domain_name}_status():
    return {{"domain": "{domain_name}", "status": "ok"}}
'''

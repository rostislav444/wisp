"""Distributed microservice scaffolding delegating migrations to supergraph.migrations."""

from __future__ import annotations

from pathlib import Path

from ..migrations import MigrationConfig, MigrationEngine
from .config import ServiceConfig, SupergraphConfig


class ServiceBuilder:
    """Scaffolds a distributed Supergraph microservice without fragile manage.py boilerplate."""

    def __init__(self, config: SupergraphConfig, base_path: Path | str = "services"):
        self.config = config
        self.base_path = Path(base_path)

    def create_service(
        self,
        name: str,
        port: int | None = None,
        database: str | None = None,
        entities: list[str] | None = None,
    ) -> ServiceConfig:
        """Create a microservice layout backed by ``supergraph.migrations``."""
        if not name or not name.replace("_", "").isalnum():
            raise ValueError(f"Invalid service name: {name}")
        if name in self.config.services:
            raise ValueError(f"Service '{name}' already exists")

        service = self.config.add_service(name, port, database)
        if entities:
            service.entities = list(entities)

        svc_path = self.base_path / name
        self._create_dirs(svc_path)
        self._write_files(svc_path, service)
        self.config.save()
        return service

    def _create_dirs(self, path: Path) -> None:
        for rel in ("models", "views", "workflows", "signals", "tests"):
            (path / rel).mkdir(parents=True, exist_ok=True)
            (path / rel / "__init__.py").write_text("", encoding="utf-8")

    def _write_files(self, path: Path, service: ServiceConfig) -> None:
        entity_names = service.entities or [service.name.title().replace("_", "")]
        pg = self.config.postgres
        db_url = f"postgresql+asyncpg://{pg.user}:{pg.password}@{pg.host}:{pg.port}/{service.database}"

        (path / "main.py").write_text(_tpl_main(service, entity_names), encoding="utf-8")
        (path / "manage.py").write_text(_tpl_manage(service), encoding="utf-8")
        (path / "models" / "models.py").write_text(_tpl_models(service.name, entity_names), encoding="utf-8")
        (path / "views" / "viewsets.py").write_text(_tpl_viewsets(service.name, entity_names), encoding="utf-8")
        (path / "requirements.txt").write_text("supergraph[postgres,redis]>=0.2.0\n", encoding="utf-8")
        (path / "Dockerfile").write_text(_tpl_dockerfile(service.port), encoding="utf-8")

        MigrationEngine(
            MigrationConfig(
                database_url=db_url,
                migrations_dir=path / "migrations",
                project_root=path,
            )
        ).init()


def _tpl_main(service: ServiceConfig, entity_names: list[str]) -> str:
    vs_imports = ", ".join(f"{e}ViewSet" for e in entity_names)
    return f'''"""FastAPI entrypoint for {service.name} service."""

import uvicorn
from supergraph import create_internal_router, create_service_app, get_service_schema, get_session
from views.viewsets import {vs_imports}

VIEWSETS = [{vs_imports}]
app = create_service_app("{service.name}", init_database=False)

for vs in VIEWSETS:
    app.include_router(create_internal_router(vs.model, get_session))


@app.get("/__schema")
async def schema():
    return get_service_schema(VIEWSETS)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port={service.port})
'''


def _tpl_manage(service: ServiceConfig) -> str:
    return f'''#!/usr/bin/env python3
"""Thin service management wrapper powered by supergraph.migrations."""

import sys
from supergraph.cli.main import app as supergraph_cli

if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] in ("makemigrations", "migrate", "downgrade", "showmigrations", "check-migrations"):
        args = [args[0], "--service", "{service.name}", *args[1:]]
    sys.exit(supergraph_cli(args))
'''


def _tpl_models(service_name: str, entity_names: list[str]) -> str:
    lines = ["import sqlalchemy as sa", "from supergraph import Base", ""]
    for entity in entity_names:
        lines.extend([
            f"class {entity}(Base):",
            f'    __tablename__ = "{service_name}_{entity.lower()}"',
            "    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)",
            "    name = sa.Column(sa.String(160), nullable=False)",
            "",
        ])
    return "\n".join(lines)


def _tpl_viewsets(service_name: str, entity_names: list[str]) -> str:
    imports = ", ".join(entity_names)
    lines = ["from supergraph import ModelViewSet", f"from models.models import {imports}", ""]
    for entity in entity_names:
        lines.extend([
            f"class {entity}ViewSet(ModelViewSet):",
            f"    model = {entity}",
            f'    service = "{service_name}"',
            "",
        ])
    return "\n".join(lines)


def _tpl_dockerfile(port: int) -> str:
    return f'''FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE {port}
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "{port}"]
'''

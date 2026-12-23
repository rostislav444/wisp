"""Configuration loading and serialization for Supergraph monolith and distributed projects."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class ServiceConfig:
    """Configuration for a single distributed service."""

    name: str
    port: int
    database: str | None = None
    entities: list[str] = field(default_factory=list)


@dataclass
class GatewayConfig:
    """Configuration for the gateway (distributed mode)."""

    port: int = 8000


@dataclass
class PostgresConfig:
    """PostgreSQL configuration."""

    host: str = "postgres"
    port: int = 5432
    user: str = "postgres"
    password: str = "postgres"


@dataclass
class SupergraphConfig:
    """Main Supergraph project configuration (monolith-first, distributed-compatible)."""

    version: int = 1
    project: str = "supergraph"
    mode: str = "monolith"
    app: str = "app:app"
    host: str = "0.0.0.0"
    port: int = 8000
    database_url: str = "sqlite+aiosqlite:///./app.db"
    migrations_dir: str = "migrations"
    graph_prefix: str = ""
    domains: list[str] = field(default_factory=list)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    services: dict[str, ServiceConfig] = field(default_factory=dict)
    postgres: PostgresConfig = field(default_factory=PostgresConfig)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SupergraphConfig:
        """Create config from dictionary, inferring distributed mode for legacy YAML."""
        gateway_data = data.get("gateway") or {}
        gateway = GatewayConfig(port=gateway_data.get("port", 8000))

        pg_data = data.get("postgres") or {}
        postgres = PostgresConfig(
            host=pg_data.get("host", "postgres"),
            port=pg_data.get("port", 5432),
            user=pg_data.get("user", "postgres"),
            password=pg_data.get("password", "postgres"),
        )

        services: dict[str, ServiceConfig] = {}
        for name, svc_data in (data.get("services") or {}).items():
            svc_data = svc_data or {}
            services[name] = ServiceConfig(
                name=name,
                port=svc_data.get("port", 8001 + len(services)),
                database=svc_data.get("database"),
                entities=list(svc_data.get("entities") or []),
            )

        domains = list(data.get("domains") or [])
        raw_mode = data.get("mode")
        if raw_mode:
            mode = str(raw_mode).strip().lower()
        elif services and not domains:
            mode = "distributed"
        else:
            mode = "monolith"

        return cls(
            version=data.get("version", 1),
            project=data.get("project", "supergraph"),
            mode=mode,
            app=data.get("app", "app:app"),
            host=data.get("host", "0.0.0.0"),
            port=data.get("port", gateway.port),
            database_url=data.get("database_url", "sqlite+aiosqlite:///./app.db"),
            migrations_dir=data.get("migrations_dir", "migrations"),
            graph_prefix=data.get("graph_prefix", ""),
            domains=domains,
            gateway=gateway,
            services=services,
            postgres=postgres,
        )

    def get_next_port(self) -> int:
        """Get next available port for a new distributed service."""
        used_ports = {self.gateway.port, self.port}
        for svc in self.services.values():
            used_ports.add(svc.port)
        port = 8001
        while port in used_ports:
            port += 1
        return port

    def add_domain(self, name: str) -> None:
        """Register a monolith domain name if not already listed."""
        if name not in self.domains:
            self.domains.append(name)

    def add_service(
        self,
        name: str,
        port: int | None = None,
        database: str | None = None,
    ) -> ServiceConfig:
        """Add a distributed microservice entry."""
        if port is None:
            port = self.get_next_port()
        if database is None:
            database = f"{name}_db"
        service = ServiceConfig(name=name, port=port, database=database)
        self.services[name] = service
        return service

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to YAML-friendly dictionary."""
        if self.mode == "monolith":
            data: dict[str, Any] = {
                "version": self.version,
                "project": self.project,
                "mode": "monolith",
                "app": self.app,
                "host": self.host,
                "port": self.port,
                "database_url": self.database_url,
                "migrations_dir": self.migrations_dir,
                "graph_prefix": self.graph_prefix,
                "domains": list(self.domains),
            }
            if self.services:
                data["services"] = _serialize_services(self.services)
            return data

        return {
            "version": self.version,
            "project": self.project,
            "mode": "distributed",
            "gateway": {"port": self.gateway.port},
            "services": _serialize_services(self.services),
            "postgres": {
                "host": self.postgres.host,
                "port": self.postgres.port,
                "user": self.postgres.user,
                "password": self.postgres.password,
            },
        }

    def save(self, path: Path | str | None = None) -> None:
        """Write configuration to YAML."""
        target = resolve_config_path(path)
        content = yaml.dump(self.to_dict(), default_flow_style=False, sort_keys=False)
        target.write_text(content, encoding="utf-8")


CONFIG_FILENAME = "wisp.yaml"
LEGACY_CONFIG_FILENAME = "supergraph.yaml"


def resolve_config_path(path: Path | str | None = None) -> Path:
    """Resolve active config file (prefers ``wisp.yaml``, falls back to ``supergraph.yaml``)."""
    if path is not None:
        return Path(path)
    primary = Path(CONFIG_FILENAME)
    if primary.exists():
        return primary
    legacy = Path(LEGACY_CONFIG_FILENAME)
    if legacy.exists():
        return legacy
    return primary


def _serialize_services(services: dict[str, ServiceConfig]) -> dict[str, Any]:
    return {
        name: {
            "port": svc.port,
            "database": svc.database,
            "entities": svc.entities,
        }
        for name, svc in services.items()
    }


def load_config(path: Path | str | None = None) -> SupergraphConfig | None:
    """Load configuration from YAML file if present (supports wisp.yaml and supergraph.yaml)."""
    cfg_path = resolve_config_path(path)
    if not cfg_path.exists():
        return None
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return SupergraphConfig.from_dict(data)

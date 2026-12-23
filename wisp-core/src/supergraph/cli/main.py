#!/usr/bin/env python3
"""Supergraph CLI - monolith-first workflow with distributed compatibility.

Commands:
    supergraph init               Initialize a monolith (default) or distributed project
    supergraph add-domain <name>  Scaffold a monolith domain module under domains/<name>
    supergraph makemigrations     Autogenerate Alembic migration from SQLAlchemy models
    supergraph migrate            Apply pending migrations
    supergraph downgrade          Revert migrations
    supergraph showmigrations     Show migration history and status
    supergraph check-migrations   Detect schema drift or pending migrations (CI gate)
    supergraph dev                Run local monolith via uvicorn --reload
    supergraph codegen            Generate TypeScript types, client, hooks, and actions
    supergraph create-service     Scaffold a distributed microservice
    supergraph sync               Generate docker-compose.yml and gateway (distributed)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .. import __version__
from .builder import ServiceBuilder
from .codegen import cmd_codegen
from .config import load_config
from .dev import cmd_dev
from .migrations import get_migration_command_handlers, register_migration_commands
from .monolith_scaffold import (
    add_domain_scaffold,
    init_distributed_project,
    init_monolith_project,
)
from .sync import ConfigSync


def cmd_init(args: argparse.Namespace) -> int:
    """Initialize a new Supergraph project (monolith by default)."""
    project_name = args.name or Path.cwd().name
    try:
        if args.mode == "distributed":
            init_distributed_project(project_name, force=args.force)
            print(f"Initialized distributed project '{project_name}'.")
            print("Next: supergraph create-service <name> && supergraph sync")
        else:
            init_monolith_project(
                project_name,
                force=args.force,
                database_url=args.database_url,
                graph_prefix=args.graph_prefix,
            )
            print(f"Initialized monolith project '{project_name}'.")
            print("Next: supergraph add-domain catalog && supergraph makemigrations && supergraph migrate && supergraph dev")
        return 0
    except Exception as exc:
        print(f"Error: {exc}")
        return 1


def cmd_add_domain(args: argparse.Namespace) -> int:
    """Add a domain module to a monolith project."""
    config = load_config()
    if not config:
        print("Error: supergraph.yaml not found. Run 'supergraph init' first.")
        return 1
    entities = [e.strip() for e in args.entities.split(",")] if args.entities else None
    try:
        domain_dir = add_domain_scaffold(config, args.name, entities=entities, force=args.force)
        print(f"Created domain '{args.name}' at {domain_dir}")
        return 0
    except Exception as exc:
        print(f"Error creating domain: {exc}")
        return 1


def cmd_create_service(args: argparse.Namespace) -> int:
    """Create a distributed microservice (backwards-compatible)."""
    config = load_config()
    if not config:
        print("Error: supergraph.yaml not found. Run 'supergraph init --mode distributed' first.")
        return 1
    try:
        ServiceBuilder(config).create_service(
            name=args.name,
            port=args.port,
            database=args.database,
            entities=args.entities.split(",") if args.entities else None,
        )
        print(f"Service '{args.name}' created!")
        return 0
    except Exception as exc:
        print(f"Error creating service: {exc}")
        return 1


def cmd_sync(args: argparse.Namespace) -> int:
    """Sync distributed configuration to docker-compose and gateway."""
    config = load_config()
    if not config:
        print("Error: supergraph.yaml not found. Run 'supergraph init' first.")
        return 1
    try:
        ConfigSync(config).sync_all()
        print("Sync completed!")
        return 0
    except Exception as exc:
        print(f"Error during sync: {exc}")
        return 1


def create_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="supergraph",
        description="Supergraph - JSON Query DSL for FastAPI monoliths and microservices",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    init_p = subparsers.add_parser("init", help="Initialize a new project (monolith by default)")
    init_p.add_argument("--name", help="Project name")
    init_p.add_argument("--mode", choices=["monolith", "distributed"], default="monolith")
    init_p.add_argument("--database-url", default="sqlite+aiosqlite:///./app.db")
    init_p.add_argument("--graph-prefix", default="", help="Optional graph mount prefix (e.g. /graph)")
    init_p.add_argument("--force", "-f", action="store_true", help="Overwrite existing files")

    dom_p = subparsers.add_parser("add-domain", help="Scaffold a monolith domain module")
    dom_p.add_argument("name", help="Domain name (snake_case)")
    dom_p.add_argument("--entities", "-e", help="Comma-separated entity names")
    dom_p.add_argument("--force", "-f", action="store_true", help="Overwrite existing domain")

    svc_p = subparsers.add_parser("create-service", help="Create a distributed microservice")
    svc_p.add_argument("name", help="Service name (snake_case)")
    svc_p.add_argument("--port", "-p", type=int, help="Service port")
    svc_p.add_argument("--database", "-d", help="Database name")
    svc_p.add_argument("--entities", "-e", help="Comma-separated entity names")

    sync_p = subparsers.add_parser("sync", help="Sync distributed config to docker-compose")
    sync_p.add_argument("--dry-run", action="store_true")

    dev_p = subparsers.add_parser("dev", help="Run local monolith dev server (uvicorn --reload)")
    dev_p.add_argument("--app", help="ASGI app target (default from supergraph.yaml: app:app)")
    dev_p.add_argument("--host", help="Bind host (default: 0.0.0.0)")
    dev_p.add_argument("--port", "-p", type=int, help="Bind port (default: 8000)")
    dev_p.add_argument("--no-reload", action="store_true", help="Disable uvicorn auto-reload")
    dev_p.add_argument("--mode", choices=["monolith", "distributed"], help="Override config mode")
    dev_p.add_argument("--detach", "-d", action="store_true", help="Distributed docker compose -d")

    cg_p = subparsers.add_parser("codegen", help="Generate TypeScript types and hooks for wisp-frontend")
    cg_p.add_argument("--url", help="Running backend URL (e.g. http://localhost:8000/__graph)")
    cg_p.add_argument("--app", help="Local ASGI app target (default: app:app)")
    cg_p.add_argument("--output", "-o", default="src/generated/supergraph.ts", help="Output .ts file path")
    cg_p.add_argument("--mode", choices=["react", "client"], default="react", help="Emit React hooks or client-only")
    cg_p.add_argument("--import-from", default="@supergraph/use-supergraph", help="Client package import specifier")

    register_migration_commands(subparsers)
    return parser


def app(args: list[str] | None = None) -> int:
    """Main CLI entrypoint returning an exit code."""
    parser = create_parser()
    parsed = parser.parse_args(args)
    if not parsed.command:
        parser.print_help()
        return 0

    handlers = {
        "init": cmd_init,
        "add-domain": cmd_add_domain,
        "create-service": cmd_create_service,
        "sync": cmd_sync,
        "dev": cmd_dev,
        "codegen": cmd_codegen,
        **get_migration_command_handlers(),
    }
    handler = handlers.get(parsed.command)
    if handler:
        return handler(parsed)
    parser.print_help()
    return 1


def main() -> None:
    """Console script entrypoint."""
    sys.exit(app())


if __name__ == "__main__":
    main()

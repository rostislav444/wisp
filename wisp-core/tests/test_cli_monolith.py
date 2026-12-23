"""Integration & adversarial tests for monolith-first CLI, dev, and codegen."""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

from supergraph import Base
from supergraph.cli.config import SupergraphConfig, load_config
from supergraph.cli.dev import build_dev_command
from supergraph.cli.main import app as cli_app
from supergraph.cli.main import create_parser
from supergraph.service import monolith, monolith_backend


def _cleanup_project_state(tmp_path: Path, before_tables: set[str], module_prefixes: tuple[str, ...]) -> None:
    monolith.clear(reset_mode=True)
    monolith_backend.clear()
    for tname in list(Base.metadata.tables.keys()):
        if tname not in before_tables:
            Base.metadata.remove(Base.metadata.tables[tname])
    for mod in list(sys.modules.keys()):
        if mod in module_prefixes or any(mod.startswith(f"{p}.") for p in module_prefixes):
            sys.modules.pop(mod, None)
    if str(tmp_path) in sys.path:
        sys.path.remove(str(tmp_path))


def test_monolith_cli_full_workflow_init_domain_migrate_codegen(tmp_path: Path, monkeypatch):
    """Scaffolded monolith works end-to-end: init -> add-domain -> makemigrations -> migrate -> check-migrations -> codegen."""
    monkeypatch.chdir(tmp_path)
    before_tables = set(Base.metadata.tables.keys())
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'dev.db'}"

    try:
        # 1. init defaults to monolith
        assert cli_app(["init", "--name", "brands-shop", "--database-url", db_url]) == 0
        cfg = load_config(tmp_path / "supergraph.yaml")
        assert cfg is not None
        assert cfg.mode == "monolith"
        assert cfg.app == "app:app"
        assert (tmp_path / "app.py").exists()
        assert (tmp_path / "migrations" / "env.py").exists()

        # 2. add-domain scaffolds models, viewsets, workflows, signals, router
        assert cli_app(["add-domain", "cli_catalog", "--entities", "CliBrand,CliItem"]) == 0
        assert (tmp_path / "domains" / "cli_catalog" / "models.py").exists()
        assert (tmp_path / "domains" / "cli_catalog" / "viewsets.py").exists()
        assert (tmp_path / "domains" / "cli_catalog" / "workflows.py").exists()
        assert (tmp_path / "domains" / "cli_catalog" / "router.py").exists()

        cfg = load_config(tmp_path / "supergraph.yaml")
        assert cfg is not None and "cli_catalog" in cfg.domains

        # Adversarial: invalid domain name and duplicate domain fail cleanly
        assert cli_app(["add-domain", "Invalid-Name"]) == 1
        assert cli_app(["add-domain", "cli_catalog"]) == 1

        # 3. migrations work immediately out of the box
        assert cli_app(["makemigrations", "-m", "init_cli_catalog"]) == 0
        assert cli_app(["migrate"]) == 0
        assert cli_app(["check-migrations"]) == 0
        assert cli_app(["showmigrations"]) == 0

        # 4. offline codegen against scaffolded app:app emits wisp-frontend compatible TS
        ts_out = tmp_path / "frontend" / "generated" / "supergraph.ts"
        assert cli_app(["codegen", "--output", str(ts_out)]) == 0
        ts = ts_out.read_text(encoding="utf-8")
        assert "createTypedHooks" not in ts
        assert "@supergraph/use-supergraph" in ts
        assert "@supergraph/use-supergraph/react" in ts
        assert "export interface CliBrand" in ts
        assert "export interface CliItem" in ts
        assert "export const CliBrandClient =" in ts
        assert "export const CliBrandHooks =" in ts
        assert "export const actions =" in ts
        assert "cliCatalogPing" in ts

        # Client-only mode omits React hooks cleanly
        ts_client = tmp_path / "frontend" / "generated" / "client_only.ts"
        assert cli_app(["codegen", "--mode", "client", "--output", str(ts_client)]) == 0
        client_src = ts_client.read_text(encoding="utf-8")
        assert "@supergraph/use-supergraph/react" not in client_src
        assert "export const CliBrandClient =" in client_src
    finally:
        _cleanup_project_state(tmp_path, before_tables, ("app", "domains"))


def test_dev_command_defaults_to_uvicorn_reload_without_docker():
    parser = create_parser()
    cfg = SupergraphConfig(mode="monolith", app="app:app", host="127.0.0.1", port=8010)

    args = parser.parse_args(["dev"])
    cmd, env = build_dev_command(args, cfg)
    assert cmd[1:4] == ["-m", "uvicorn", "app:app"]
    assert "--reload" in cmd
    assert "--port" in cmd and "8010" in cmd
    assert env["SUPERGRAPH_MODE"] == "monolith"

    args_no_reload = parser.parse_args(["dev", "--no-reload", "--port", "9000"])
    cmd2, _ = build_dev_command(args_no_reload, cfg)
    assert "--reload" not in cmd2
    assert "9000" in cmd2

    dist_args = parser.parse_args(["dev", "--mode", "distributed", "-d"])
    dist_cmd, _ = build_dev_command(dist_args, cfg)
    assert "up" in dist_cmd and "-d" in dist_cmd


def test_distributed_compatibility_and_legacy_yaml_inference(tmp_path: Path, monkeypatch):
    """Distributed init, create-service, sync, and legacy YAML mode detection remain intact."""
    monkeypatch.chdir(tmp_path)

    # Legacy YAML without `mode` key infers distributed when `services` is populated
    legacy = {
        "version": 1,
        "project": "legacy-ms",
        "gateway": {"port": 8000},
        "services": {"orders": {"port": 8001, "database": "orders_db"}},
    }
    legacy_path = tmp_path / "legacy.yaml"
    legacy_path.write_text(yaml.dump(legacy), encoding="utf-8")
    inferred = load_config(legacy_path)
    assert inferred is not None and inferred.mode == "distributed"

    # Fresh distributed project
    assert cli_app(["init", "--mode", "distributed", "--name", "ms-demo"]) == 0
    assert cli_app(["create-service", "dist_orders", "--entities", "DistOrder"]) == 0
    assert cli_app(["sync"]) == 0

    svc_dir = tmp_path / "services" / "dist_orders"
    assert (svc_dir / "main.py").exists()
    assert (svc_dir / "migrations" / "env.py").exists()
    assert (tmp_path / "docker-compose.yml").exists()
    # Thin manage.py delegates to supergraph.cli.main instead of 300-line boilerplate
    manage_src = (svc_dir / "manage.py").read_text(encoding="utf-8")
    assert "supergraph.cli.main" in manage_src
    assert len(manage_src.splitlines()) < 25

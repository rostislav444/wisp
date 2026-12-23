"""Development server command: monolith uvicorn --reload by default, docker compose for distributed."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import SupergraphConfig, load_config


def build_dev_command(
    args: argparse.Namespace,
    config: SupergraphConfig | None,
) -> tuple[list[str], dict[str, str]]:
    """Build subprocess command and env for ``supergraph dev``."""
    mode = getattr(args, "mode", None) or (config.mode if config else "monolith")
    env = dict(os.environ)

    if mode == "distributed":
        compose_cmd = _resolve_compose_cmd()
        cmd = [*compose_cmd, "up", "--build"]
        if getattr(args, "detach", False):
            cmd.append("-d")
        return cmd, env

    app_target = getattr(args, "app", None) or (config.app if config else "app:app")
    host = getattr(args, "host", None) or (config.host if config else "0.0.0.0")
    port = getattr(args, "port", None) or (config.port if config else 8000)
    reload_enabled = not getattr(args, "no_reload", False)

    env.setdefault("WISP_MODE", "monolith")
    env.setdefault("SUPERGRAPH_MODE", "monolith")
    if config and config.database_url and "DATABASE_URL" not in env:
        env["DATABASE_URL"] = config.database_url

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        app_target,
        "--host",
        str(host),
        "--port",
        str(port),
    ]
    if reload_enabled:
        cmd.append("--reload")
    return cmd, env


def cmd_dev(args: argparse.Namespace) -> int:
    """Launch local monolith via uvicorn --reload (or docker compose in distributed mode)."""
    cwd = Path.cwd()
    config = load_config()
    mode = getattr(args, "mode", None) or (config.mode if config else "monolith")

    if mode == "distributed" and config is None:
        print("Error: wisp.yaml not found for distributed mode.")
        return 1

    cmd, env = build_dev_command(args, config)
    print(f"Starting Wisp ({mode}): {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, cwd=cwd, env=env)
        return result.returncode
    except KeyboardInterrupt:
        return 0


def _resolve_compose_cmd() -> list[str]:
    if shutil.which("docker"):
        return ["docker", "compose"]
    return ["docker-compose"]

"""TypeScript codegen CLI command compatible with wisp-frontend (use-supergraph)."""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path
from typing import Any

import httpx

from ..core.typescript_generator import generate_typescript
from .config import load_config


def cmd_codegen(args: argparse.Namespace) -> int:
    """Generate TypeScript types, client methods, React hooks, and workflow actions."""
    cwd = Path.cwd()
    config = load_config(cwd / "supergraph.yaml")
    include_react = (getattr(args, "mode", "react") or "react") != "client"
    import_from = getattr(args, "import_from", None) or "@supergraph/use-supergraph"
    output_path = Path(getattr(args, "output", None) or "src/generated/supergraph.ts")

    url = getattr(args, "url", None)
    try:
        if url:
            ts_source = _codegen_from_url(url, include_react=include_react, import_from=import_from)
        else:
            app_target = getattr(args, "app", None) or (config.app if config else "app:app")
            graph = _load_graph_from_app(app_target, cwd)
            ts_source = generate_typescript(
                graph,
                include_react_hooks=include_react,
                import_from=import_from,
            )
    except Exception as exc:
        print(f"Error generating TypeScript types: {exc}")
        return 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(ts_source, encoding="utf-8")
    print(f"Generated TypeScript definitions: {output_path}")
    return 0


def _codegen_from_url(
    url: str,
    *,
    include_react: bool,
    import_from: str,
) -> str:
    cleaned = url.rstrip("/")
    if cleaned.endswith("/__graph.ts"):
        resp = httpx.get(cleaned, timeout=30.0)
        resp.raise_for_status()
        return resp.text

    schema_url = cleaned if cleaned.endswith("/__graph") else f"{cleaned}/__graph"
    resp = httpx.get(schema_url, timeout=30.0)
    resp.raise_for_status()
    graph = resp.json()
    return generate_typescript(
        graph,
        include_react_hooks=include_react,
        import_from=import_from,
    )


def _load_graph_from_app(app_target: str, cwd: Path) -> dict[str, Any]:
    if ":" not in app_target:
        raise ValueError(f"Expected '<module>:<attr>' for --app, got '{app_target}'")
    module_name, attr_name = app_target.split(":", 1)

    cwd_str = str(cwd.resolve())
    added = False
    if cwd_str not in sys.path:
        sys.path.insert(0, cwd_str)
        added = True
    try:
        mod = importlib.import_module(module_name)
        app_obj = getattr(mod, attr_name)
        if callable(app_obj) and not hasattr(app_obj, "state"):
            app_obj = app_obj()
        graph = getattr(getattr(app_obj, "state", None), "graph", None)
        if not isinstance(graph, dict):
            raise RuntimeError(
                f"Application '{app_target}' does not expose a compiled graph on app.state.graph"
            )
        return graph
    finally:
        if added and cwd_str in sys.path:
            sys.path.remove(cwd_str)

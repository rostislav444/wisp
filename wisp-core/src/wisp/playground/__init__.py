"""Supergraph Playground - visual query builder and schema inspector.

Serves the bundled React frontend both from wheel installs
(``supergraph/playground/dist``) and editable checkouts
(``supergraph/api/playground``).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles


def resolve_dist_path() -> Path:
    """Resolve the bundled Playground dist directory."""
    override = os.environ.get("WISP_PLAYGROUND_DIST") or os.environ.get("SUPERGRAPH_PLAYGROUND_DIST")
    if override:
        return Path(override)

    packaged = Path(__file__).parent / "dist"
    if (packaged / "index.html").exists():
        return packaged

    editable_bundle = Path(__file__).parent.parent / "api" / "playground"
    if (editable_bundle / "index.html").exists():
        return editable_bundle

    return packaged


DIST_PATH = resolve_dist_path()


def _active_dist_path() -> Path:
    override = os.environ.get("WISP_PLAYGROUND_DIST") or os.environ.get("SUPERGRAPH_PLAYGROUND_DIST")
    if override:
        return Path(override)
    if (DIST_PATH / "index.html").exists():
        return DIST_PATH
    return resolve_dist_path()


def get_playground_html(
    *,
    api_url: str = "/query",
    graph_url: str = "/__graph",
    title: str = "Wisp Playground",
    assets_path: str = "/playground/assets",
    base_path: str = "/playground",
) -> str:
    """Return Playground HTML with injected runtime configuration."""
    dist_path = _active_dist_path()
    index_path = dist_path / "index.html"
    if not index_path.exists():
        raise FileNotFoundError(
            f"Playground not found at {index_path}. "
            "Make sure the playground is built and included in the package."
        )

    html = index_path.read_text(encoding="utf-8")
    normalized_base = base_path.rstrip("/") or "/"
    config_payload = json.dumps(
        {
            "apiUrl": api_url,
            "graphUrl": graph_url,
            "basePath": normalized_base,
        }
    )
    config_script = f"\n    <script>window.SUPERGRAPH_CONFIG = {config_payload};</script>\n"

    html = re.sub(r"<title>.*?</title>", f"<title>{title}</title>", html, count=1)
    html = html.replace("</head>", f"{config_script}</head>")
    html = html.replace('="/assets/', f'="{assets_path}/')
    html = html.replace("='/assets/", f"='{assets_path}/")
    favicon_prefix = "" if normalized_base == "/" else normalized_base
    html = html.replace('="/favicon.svg"', f'="{favicon_prefix}/favicon.svg"')
    html = html.replace("='/favicon.svg'", f"='{favicon_prefix}/favicon.svg'")
    return html


def mount_playground(
    app: FastAPI,
    path: str = "/playground",
    api_url: str = "/query",
    graph_url: str = "/__graph",
    title: str = "Wisp Playground",
) -> None:
    """Mount the bundled Playground SPA and assets onto a FastAPI app."""
    normalized_path = path.rstrip("/") or "/playground"
    assets_path = f"{normalized_path}/assets"
    dist_path = _active_dist_path()

    dist_assets = dist_path / "assets"
    if dist_assets.exists() and dist_assets.is_dir():
        app.mount(
            assets_path,
            StaticFiles(directory=str(dist_assets)),
            name=f"supergraph_playground_assets_{normalized_path.strip('/').replace('/', '_')}",
        )

    favicon_file = dist_path / "favicon.svg"
    if favicon_file.exists():

        @app.get(f"{normalized_path}/favicon.svg", include_in_schema=False)
        async def playground_favicon():
            return FileResponse(favicon_file, media_type="image/svg+xml")

    static_path = Path(__file__).parent / "static"
    iam_html_path = static_path / "iam-visualizer.html"
    if iam_html_path.exists():

        @app.get(
            f"{normalized_path}/iam-visualizer.html",
            response_class=HTMLResponse,
            include_in_schema=False,
        )
        async def iam_visualizer():
            return iam_html_path.read_text(encoding="utf-8")

    async def _render_playground():
        return get_playground_html(
            api_url=api_url,
            graph_url=graph_url,
            title=title,
            assets_path=assets_path,
            base_path=normalized_path,
        )

    for route in (
        normalized_path,
        f"{normalized_path}/",
        f"{normalized_path}/schema",
        f"{normalized_path}/schema/{{subpath:path}}",
        f"{normalized_path}/iam",
        f"{normalized_path}/iam/{{subpath:path}}",
    ):
        app.add_api_route(
            route,
            _render_playground,
            methods=["GET"],
            response_class=HTMLResponse,
            include_in_schema=False,
        )


def is_bundled() -> bool:
    """Return True if the compiled Playground bundle is available."""
    return (_active_dist_path() / "index.html").exists()


__all__ = [
    "get_playground_html",
    "mount_playground",
    "is_bundled",
    "resolve_dist_path",
    "DIST_PATH",
]

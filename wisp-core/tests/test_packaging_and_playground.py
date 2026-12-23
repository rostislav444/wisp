"""Integration & adversarial tests for Step 1: packaging, clean defaults, and Playground."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

import wisp
from wisp import create_supergraph_app, mount_playground
from wisp.api.iam import db as iam_db
from wisp.api.router import get_principal
from wisp.playground import get_playground_html, is_bundled, resolve_dist_path


SAMPLE_GRAPH = {
    "version": 1,
    "services": {
        "catalog": {"url": "http://catalog"},
    },
    "entities": {
        "Brand": {
            "service": "catalog",
            "table": "brands",
            "keys": ["id"],
            "fields": {
                "id": {"type": "int", "nullable": False, "filters": ["eq", "in"]},
                "name": {"type": "string", "nullable": False, "filters": ["eq", "icontains"]},
            },
            "relations": {},
        },
        "Product": {
            "service": "catalog",
            "table": "products",
            "keys": ["id"],
            "fields": {
                "id": {"type": "int", "nullable": False, "filters": ["eq", "in"]},
                "title": {"type": "string", "nullable": False, "filters": ["eq", "icontains"]},
                "brand_id": {
                    "type": "int",
                    "nullable": False,
                    "filters": ["eq", "in"],
                    "fk": {"target_table": "brands", "target_column": "id", "target_entity": "Brand"},
                },
            },
            "relations": {
                "brand": {
                    "target": "Brand",
                    "cardinality": "one",
                    "ref": {"from_field": "brand_id", "to_field": "id"},
                }
            },
        },
    },
    "workflow_schemas": {
        "catalog": {
            "reindex": {"name": "reindex", "description": "Reindex catalog"},
        }
    },
}


def test_pyproject_core_deps_extras_and_version_sync():
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data["project"]

    assert project["name"] == "wisp"
    assert wisp.__version__ == project["version"]

    # Backwards-compat alias `supergraph` forwards to exact same `wisp` singletons
    import supergraph
    from supergraph.api.router import get_principal as legacy_get_principal

    assert supergraph.Base is wisp.Base
    assert supergraph.create_monolith_app is wisp.create_monolith_app
    assert legacy_get_principal is get_principal

    core_deps = " ".join(project["dependencies"]).lower()
    for pkg in ("fastapi", "httpx", "pydantic", "sqlalchemy", "alembic", "uvicorn"):
        assert pkg in core_deps, f"Missing core dependency: {pkg}"

    extras = project["optional-dependencies"]
    assert "asyncpg" in " ".join(extras["postgres"]).lower()
    assert "aiosqlite" in " ".join(extras["sqlite"]).lower()
    assert "redis" in " ".join(extras["redis"]).lower()
    assert "dev" in data["dependency-groups"]


@pytest.mark.asyncio
async def test_default_principal_has_no_hardcoded_rc_ids():
    principal = await get_principal()
    assert principal.rc_ids == []
    assert principal.roles == ["user"]


def test_iam_db_is_lazy_and_respects_database_url(monkeypatch):
    monkeypatch.delenv("IAM_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    assert iam_db.get_iam_database_url() == "sqlite+aiosqlite:///:memory:"

    monkeypatch.setenv("IAM_DATABASE_URL", "sqlite+aiosqlite:///custom_iam.db")
    assert iam_db.get_iam_database_url() == "sqlite+aiosqlite:///custom_iam.db"


def test_create_supergraph_app_is_idempotent_no_duplicate_routes():
    r1 = create_supergraph_app(SAMPLE_GRAPH)
    count_after_first = len(r1.routes)
    r2 = create_supergraph_app(SAMPLE_GRAPH)
    assert r1 is r2
    assert len(r2.routes) == count_after_first


def test_playground_fallback_when_dist_missing(monkeypatch):
    monkeypatch.delenv("WISP_PLAYGROUND_DIST", raising=False)
    resolved = resolve_dist_path()
    assert (resolved / "index.html").exists()
    assert is_bundled() is True

    html = get_playground_html(
        api_url="/query",
        graph_url="/__graph",
        title="Custom Monolith Playground",
        base_path="/playground",
    )
    assert "<title>Custom Monolith Playground</title>" in html
    assert '"basePath": "/playground"' in html
    assert '"/playground/assets/' in html
    assert '"/playground/favicon.svg"' in html


@pytest.mark.asyncio
async def test_playground_and_schema_introspection_live_asgi():
    app = FastAPI()
    app.include_router(create_supergraph_app(SAMPLE_GRAPH))
    mount_playground(app, path="/playground", title="Brands Playground")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pg = await client.get("/playground")
        assert pg.status_code == 200
        assert "<title>Brands Playground</title>" in pg.text
        assert "window.SUPERGRAPH_CONFIG" in pg.text

        # Every script/stylesheet asset referenced in Playground HTML must serve 200.
        asset_urls = re.findall(r'(?:src|href)="(/playground/assets/[^"]+)"', pg.text)
        assert len(asset_urls) >= 2
        for asset_url in asset_urls:
            asset_resp = await client.get(asset_url)
            assert asset_resp.status_code == 200, f"Failed asset: {asset_url}"
            assert len(asset_resp.content) > 100

        fav = await client.get("/playground/favicon.svg")
        assert fav.status_code == 200
        assert "svg" in fav.text.lower()

        # SPA routes should resolve cleanly on direct reload.
        for spa_path in ("/playground/schema", "/playground/schema/hcl", "/playground/iam"):
            spa = await client.get(spa_path)
            assert spa.status_code == 200
            assert "window.SUPERGRAPH_CONFIG" in spa.text

        # Schema introspection endpoints used by Playground & codegen.
        graph_resp = await client.get("/__graph")
        assert graph_resp.status_code == 200
        graph_json = graph_resp.json()
        assert set(graph_json["entities"].keys()) == {"Brand", "Product"}

        hcl_resp = await client.get("/__graph.hcl")
        assert hcl_resp.status_code == 200
        assert "Brand" in hcl_resp.text and "Product" in hcl_resp.text

        ts_resp = await client.get("/__graph.ts")
        assert ts_resp.status_code == 200
        assert "Product" in ts_resp.text

        wf_resp = await client.get("/__graph/workflows")
        assert wf_resp.status_code == 200
        assert "reindex" in wf_resp.json()["workflows"]["catalog"]

        ent_resp = await client.get("/__graph/entity/Product")
        assert ent_resp.status_code == 200
        assert ent_resp.json()["fields"]["brand_id"]["foreignKey"]["entity"] == "Brand"

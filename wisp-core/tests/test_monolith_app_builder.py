"""Integration & adversarial tests for create_monolith_app and DomainModule."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from supergraph import (
    AccessConfig,
    Base,
    DomainModule,
    ModelViewSet,
    Principal,
    Workflow,
    create_monolith_app,
    domain_from_package,
)
from supergraph.service import monolith, monolith_backend


class MonoBrand(Base):
    __tablename__ = "mono_test_brands"

    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
    slug = sa.Column(sa.String(64), nullable=False, unique=True)
    name = sa.Column(sa.String(120), nullable=False)
    is_active = sa.Column(sa.Boolean, nullable=False, default=True)


class MonoProduct(Base):
    __tablename__ = "mono_test_products"

    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
    brand_id = sa.Column(sa.Integer, sa.ForeignKey("mono_test_brands.id"), nullable=False)
    sku = sa.Column(sa.String(64), nullable=False, unique=True)
    title = sa.Column(sa.String(160), nullable=False)
    price_cents = sa.Column(sa.Integer, nullable=False)
    is_active = sa.Column(sa.Boolean, nullable=False, default=True)


class MonoOrder(Base):
    __tablename__ = "mono_test_orders"

    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
    company_id = sa.Column(sa.Integer, nullable=False)
    product_id = sa.Column(sa.Integer, sa.ForeignKey("mono_test_products.id"), nullable=False)
    qty = sa.Column(sa.Integer, nullable=False)
    total_cents = sa.Column(sa.Integer, nullable=False)
    status = sa.Column(sa.String(32), nullable=False, default="new")
    is_active = sa.Column(sa.Boolean, nullable=False, default=True)


class MonoBrandViewSet(ModelViewSet):
    model = MonoBrand


class MonoProductViewSet(ModelViewSet):
    model = MonoProduct


class MonoOrderViewSet(ModelViewSet):
    model = MonoOrder
    access = AccessConfig.direct("company_id")


class PlaceOrderInput(BaseModel):
    company_id: int
    product_id: int
    qty: int = Field(ge=1)


class PlaceOrderOutput(BaseModel):
    order_id: int
    total_cents: int


class PlaceOrderWorkflow(Workflow):
    name = "orders.place"
    description = "Place an order across catalog and orders in one DB transaction"
    input_schema = PlaceOrderInput
    output_schema = PlaceOrderOutput

    async def execute(self, input: PlaceOrderInput, session) -> PlaceOrderOutput:
        res = await session.execute(
            sa.select(MonoProduct).where(MonoProduct.id == input.product_id)
        )
        product = res.scalar_one_or_none()
        if product is None:
            raise ValueError(f"Product {input.product_id} not found")
        total = product.price_cents * input.qty
        order = MonoOrder(
            company_id=input.company_id,
            product_id=product.id,
            qty=input.qty,
            total_cents=total,
            status="confirmed",
        )
        session.add(order)
        await session.flush()
        return PlaceOrderOutput(order_id=order.id, total_cents=total)


def _header_principal(request: Request) -> Principal:
    company = request.headers.get("x-company-id")
    role = request.headers.get("x-role", "user")
    extra: dict = {}
    if company:
        extra["company_ids"] = [int(company)]
    if role == "superadmin":
        extra["is_superadmin"] = True
    return Principal(id=42, roles=[role], extra=extra)


@pytest.fixture(autouse=True)
def _reset_monolith_after_test():
    yield
    monolith.clear(reset_mode=True)
    monolith_backend.clear()


@pytest.mark.asyncio
async def test_monolith_full_stack_zero_http_hops_and_custom_routers(tmp_path: Path, monkeypatch):
    """End-to-end monolith test with 2 domains, cross-domain FK expand, workflows,
    custom REST routers beside /graph, IAM isolation, healthcheck, and lifecycle hooks.
    """
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    monkeypatch.setenv("RBAC_MUTATION_SHIELD", "on")

    # Adversarial network guard: fail loudly if ANY real TCP/HTTP call is attempted.
    orig_send = httpx.AsyncClient.send

    async def guarded_send(self, request, *args, **kwargs):
        if not isinstance(self._transport, httpx.ASGITransport):
            raise AssertionError(f"Unexpected network HTTP call inside monolith: {request.url}")
        return await orig_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", guarded_send)

    events: list[str] = []

    catalog_router = APIRouter(tags=["catalog-rest"])

    @catalog_router.get("/featured")
    async def featured_products():
        return {"featured": True, "source": "custom-rest"}

    import_router = APIRouter(prefix="/api/import", tags=["importer"])

    @import_router.post("/run")
    async def run_import():
        return {"imported": 3, "status": "ok"}

    root_router = APIRouter()

    @root_router.get("/")
    async def landing():
        return {"app": "brands-monolith"}

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'monolith_e2e.db'}"

    async def on_catalog_up():
        events.append("catalog:up")

    def on_app_down():
        events.append("app:down")

    app = create_monolith_app(
        domains=[
            DomainModule(
                name="catalog",
                viewsets=[MonoBrandViewSet, MonoProductViewSet],
                routers=[catalog_router],
                router_prefix="/api/catalog",
                on_startup=[on_catalog_up],
            ),
            DomainModule(
                name="orders",
                viewsets=[MonoOrderViewSet],
                workflows=[PlaceOrderWorkflow],
                rbac_module="sales",
            ),
        ],
        title="Brands Monolith",
        database_url=db_url,
        graph_prefix="/graph",
        init_database=True,
        playground=True,
        get_principal_override=_header_principal,
        routers=[import_router, root_router],
        on_startup=[lambda: events.append("app:up")],
        on_shutdown=[on_app_down],
    )

    async with app.router.lifespan_context(app):
        assert events == ["catalog:up", "app:up"]

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Unified healthcheck hits real DB
            health = await client.get("/health")
            assert health.status_code == 200
            hdata = health.json()
            assert hdata["status"] == "ok"
            assert hdata["mode"] == "monolith"
            assert hdata["database"] == "ok"
            assert hdata["domains"] == ["catalog", "orders"]
            assert hdata["entities"] == 3
            assert hdata["workflows"] == 1

            # 2. Custom REST routers live cleanly beside /graph
            assert (await client.get("/")).json() == {"app": "brands-monolith"}
            assert (await client.get("/api/catalog/featured")).json()["featured"] is True
            assert (await client.post("/api/import/run")).json()["imported"] == 3

            # 3. Playground points to /graph/query and /graph/__graph
            pg = await client.get("/playground")
            assert pg.status_code == 200
            assert '"/graph/query"' in pg.text
            assert '"/graph/__graph"' in pg.text

            # 4. Mutations through POST /graph (no trailing-slash redirect!)
            admin_headers = {"x-role": "superadmin"}
            r_brand = await client.post(
                "/graph",
                headers=admin_headers,
                json={"create": {"MonoBrand": {"data": {"slug": "nike", "name": "Nike"}, "response": ["id", "name"]}}},
            )
            assert r_brand.status_code == 200
            brand_id = r_brand.json()["mutations"][0]["data"]["id"]

            r_prod1 = await client.post(
                "/graph/query",
                headers=admin_headers,
                json={
                    "create": {
                        "MonoProduct": {
                            "data": {"brand_id": brand_id, "sku": "NK-1", "title": "Pegasus", "price_cents": 12000},
                            "response": ["id", "sku"],
                        }
                    }
                },
            )
            assert r_prod1.status_code == 200
            prod1_id = r_prod1.json()["mutations"][0]["data"]["id"]

            r_prod2 = await client.post(
                "/graph/query",
                headers=admin_headers,
                json={
                    "create": {
                        "MonoProduct": {
                            "data": {"brand_id": brand_id, "sku": "NK-2", "title": "Vomero", "price_cents": 18000},
                            "response": ["id"],
                        }
                    }
                },
            )
            assert r_prod2.status_code == 200
            prod2_id = r_prod2.json()["mutations"][0]["data"]["id"]

            # 5. Cross-domain workflow execution (in-process, single DB tx)
            wf_ok = await client.post(
                "/graph/actions/orders/orders.place",
                headers=admin_headers,
                json={"company_id": 10, "product_id": prod1_id, "qty": 2},
            )
            assert wf_ok.status_code == 200
            wf_payload = wf_ok.json()
            assert wf_payload["success"] is True
            assert wf_payload["data"]["total_cents"] == 24000

            # Second order for company 20
            wf_c20 = await client.post(
                "/graph/actions/orders/orders.place",
                headers=admin_headers,
                json={"company_id": 20, "product_id": prod2_id, "qty": 1},
            )
            assert wf_c20.status_code == 200

            # Adversarial workflow validation error -> 422
            wf_bad = await client.post(
                "/graph/actions/orders/orders.place",
                headers=admin_headers,
                json={"company_id": 10, "product_id": prod1_id, "qty": 0},
            )
            assert wf_bad.status_code == 422

            # 6. Cross-domain query with expand (orders -> catalog MonoProduct)
            q_orders = await client.post(
                "/graph/query",
                headers={"x-company-id": "10", "x-role": "user"},
                json={
                    "MonoOrder": {
                        "fields": ["id", "company_id", "qty", "total_cents"],
                        "expand": {"product": ["id", "sku", "title"]},
                    }
                },
            )
            assert q_orders.status_code == 200, q_orders.text
            items = q_orders.json()["data"]["items"]
            # IAM tenant guard: company 10 sees ONLY its own order (not company 20's!)
            assert len(items) == 1
            assert items[0]["company_id"] == 10
            assert items[0]["product"]["sku"] == "NK-1"

            # Adversarial IAM write guard: company 10 CANNOT create order for company 20
            cross_write = await client.post(
                "/graph/query",
                headers={"x-company-id": "10", "x-role": "user"},
                json={
                    "create": {
                        "MonoOrder": {
                            "data": {"company_id": 20, "product_id": prod1_id, "qty": 1, "total_cents": 12000}
                        }
                    }
                },
            )
            assert cross_write.status_code == 403

            # 7. Aggregate + group_by query
            q_agg = await client.post(
                "/graph/query",
                headers=admin_headers,
                json={
                    "MonoProduct": {
                        "group_by": ["brand_id"],
                        "aggregate": [
                            {"fn": "count", "as": "cnt"},
                            {"fn": "sum", "field": "price_cents", "as": "sum_price"},
                        ],
                    }
                },
            )
            assert q_agg.status_code == 200
            agg_items = q_agg.json()["data"]["items"]
            assert len(agg_items) == 1
            assert agg_items[0]["cnt"] == 2
            assert agg_items[0]["sum_price"] == 30000

    assert events == ["catalog:up", "app:up", "app:down"]


def test_duplicate_entity_raises_clear_error(tmp_path: Path):
    """Adversarial: two domains exporting the same entity must fail loudly."""
    with pytest.raises(ValueError, match="Duplicate entity 'MonoBrand'"):
        create_monolith_app(
            domains=[
                DomainModule(name="catalog_a", viewsets=[MonoBrandViewSet]),
                DomainModule(name="catalog_b", viewsets=[MonoBrandViewSet]),
            ],
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'dup.db'}",
        )


def test_domain_from_package_loads_convention_submodules(tmp_path: Path):
    pkg_dir = tmp_path / "sample_domain_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "models.py").write_text(
        "import sqlalchemy as sa\n"
        "from supergraph import Base\n"
        "class PkgTag(Base):\n"
        "    __tablename__ = 'pkg_test_tags'\n"
        "    id = sa.Column(sa.Integer, primary_key=True)\n"
        "    name = sa.Column(sa.String(64), nullable=False)\n",
        encoding="utf-8",
    )
    (pkg_dir / "viewsets.py").write_text(
        "from supergraph import ModelViewSet\n"
        "from .models import PkgTag\n"
        "class PkgTagViewSet(ModelViewSet):\n"
        "    model = PkgTag\n",
        encoding="utf-8",
    )
    (pkg_dir / "router.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/tags')\n"
        "@router.get('/ping')\n"
        "async def ping(): return {'pong': True}\n",
        encoding="utf-8",
    )

    sys.path.insert(0, str(tmp_path))
    before_tables = set(Base.metadata.tables.keys())
    try:
        dm = domain_from_package("tags", "sample_domain_pkg")
        assert dm.name == "tags"
        assert len(dm.viewsets) == 1
        assert len(dm.routers) == 1
        app = create_monolith_app(
            [dm],
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'pkg.db'}",
            playground=False,
        )
        assert "PkgTag" in app.state.graph["entities"]
    finally:
        for tname in list(Base.metadata.tables.keys()):
            if tname not in before_tables:
                Base.metadata.remove(Base.metadata.tables[tname])
        for mod in list(sys.modules.keys()):
            if mod == "sample_domain_pkg" or mod.startswith("sample_domain_pkg."):
                sys.modules.pop(mod, None)
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))

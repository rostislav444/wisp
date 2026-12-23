"""
Supergraph Gateway - main entry point for creating a gateway application.

Usage:
    from supergraph import Gateway

    gateway = Gateway(
        services={
            "person": "http://person:8002",
            "property": "http://property:8001",
            "relations": "http://relations:8003",
        },
    )

    app = gateway.app
"""

from __future__ import annotations


import asyncio
import os
from typing import Any, List, Optional

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from .api import create_supergraph_app
from .core.hcl import to_hcl, transform_graph_to_new_format
from .playground import mount_playground


class Gateway:
    """
    Supergraph Gateway that auto-discovers schemas from services.

    Features:
    - Fetches schemas from all services at startup
    - Merges schemas and applies attached relations
    - Generates and saves supergraph.hcl
    - Provides FastAPI app with query/mutation endpoints
    """

    def __init__(
        self,
        services: dict[str, str],
        *,
        title: str = "Supergraph Gateway",
        cors_origins: Optional[List[str]] = None,
        hcl_output_path: Optional[str] = None,
        playground: bool = True,
        playground_path: str = "/playground",
        redis_url: Optional[str] = None,
    ):
        """
        Initialize gateway.

        Args:
            services: Dict of service name -> URL
            title: FastAPI app title
            cors_origins: CORS allowed origins (default: localhost:3000)
            hcl_output_path: Path to save supergraph.hcl (default: ./supergraph.hcl)
            playground: Enable visual playground (default: True)
            playground_path: URL path for playground (default: /playground)
            redis_url: Redis URL for WebSocket subscriptions (optional)
        """
        self.services = services
        self.title = title
        self.cors_origins = cors_origins or ["http://localhost:3000", "http://127.0.0.1:3000"]
        self.hcl_output_path = hcl_output_path or self._default_hcl_path()
        self.playground_enabled = playground
        self.playground_path = playground_path
        self.redis_url = redis_url or os.getenv("REDIS_URL")

        # Build graph
        self.graph = self._build_graph()

        # Save HCL
        self._save_hcl()

        # Create FastAPI app
        self.app = self._create_app()

        # Store reference to gateway on app for refresh endpoint
        self.app.state.gateway = self

    def _default_hcl_path(self) -> str:
        """Get default HCL output path."""
        # Try to find the caller's directory
        import inspect
        frame = inspect.currentframe()
        if frame and frame.f_back and frame.f_back.f_back:
            caller_file = frame.f_back.f_back.f_globals.get("__file__")
            if caller_file:
                return os.path.join(os.path.dirname(caller_file), "supergraph.hcl")
        return "supergraph.hcl"

    def _build_graph(self) -> dict[str, Any]:
        """Build graph by discovering schemas from services."""
        try:
            return self._discover_schemas_sync()
        except Exception as e:
            print(f"Warning: Could not discover schemas: {e}")
            return {"version": 1, "services": {}, "entities": {}}

    def _discover_schemas_sync(self) -> dict[str, Any]:
        """Synchronous wrapper for schema discovery."""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    return pool.submit(lambda: asyncio.run(self._discover_schemas())).result()
            else:
                return asyncio.run(self._discover_schemas())
        except RuntimeError:
            return asyncio.run(self._discover_schemas())

    async def _discover_schemas(self) -> dict[str, Any]:
        """Discover schemas from all services."""
        async with httpx.AsyncClient() as client:
            tasks = [
                self._fetch_schema(client, name, url)
                for name, url in self.services.items()
            ]
            results = await asyncio.gather(*tasks)

        # Merge schemas
        entities = {}
        websockets = {}
        attached_relations = []
        # Nested map: service_name → { workflow_name: schema_def }.
        # Populated per-service (not flattened) so the gateway proxy
        # can route `/actions/{service}/{name}` without having to parse
        # dotted workflow names.
        workflow_schemas: dict[str, dict[str, Any]] = {}

        service_names = list(self.services.keys())

        for idx, schema in enumerate(results):
            if schema is None:
                continue

            service_name = service_names[idx] if idx < len(service_names) else None

            # Merge HTTP entities
            for entity_name, entity_def in schema.get("entities", {}).items():
                entities[entity_name] = entity_def

            # Merge WebSocket entities
            for ws_name, ws_def in schema.get("websockets", {}).items():
                websockets[ws_name] = ws_def

            # Collect attached relations
            if "attached_relations" in schema:
                attached_relations.extend(schema["attached_relations"])

            # Collect workflow schemas (supergraph.workflows with
            # Pydantic input/output schemas emit a 'workflows' block).
            if service_name and isinstance(schema.get("workflows"), dict):
                workflow_schemas[service_name] = schema["workflows"]

        # Apply attached relations
        print(f"[Gateway] Discovered {len(entities)} entities, {len(attached_relations)} attached_relations")
        if attached_relations:
            print(f"[Gateway] First 3 attach: {[a.get('name') for a in attached_relations[:3]]}")
        for attach in attached_relations:
            parent_entity = attach.get("parent_entity")
            if parent_entity in entities:
                if "relations" not in entities[parent_entity]:
                    entities[parent_entity]["relations"] = {}

                rel_name = attach["name"]
                rel_def = {
                    "target": attach["target_entity"],
                    "cardinality": attach.get("cardinality", "many"),
                }

                # Copy provider relation fields
                if attach.get("kind"):
                    rel_def["kind"] = attach["kind"]
                if attach.get("provider"):
                    rel_def["provider"] = attach["provider"]
                if attach.get("type"):
                    rel_def["type"] = attach["type"]
                if attach.get("status"):
                    rel_def["status"] = attach["status"]
                if attach.get("direction"):
                    rel_def["direction"] = attach["direction"]

                # Copy through/ref for legacy format
                if attach.get("through"):
                    rel_def["through"] = attach["through"]
                if attach.get("ref"):
                    rel_def["ref"] = attach["ref"]

                entities[parent_entity]["relations"][rel_name] = rel_def

        # Resolve every FK's target entity deterministically from its target
        # TABLE now that every service's schema (and therefore every
        # entity's own `table`) is known — this is the ONE place in the
        # whole request lifecycle that decides an FK's target, and it never
        # guesses a name (see `core/fk_resolution.py` for the incident this
        # replaced: a per-query naming-convention fallback that silently
        # resolved a wherehouse FK to an unrelated catalogue entity). Must
        # run AFTER attached relations are merged above and BEFORE
        # `transform_graph_to_new_format`, so both `/__graph` and the
        # validator see the same resolved (or honestly-unresolved) `fk`
        # metadata — there is no second copy of this decision anywhere else.
        from .core.fk_resolution import resolve_fk_targets

        fk_report = resolve_fk_targets(entities)
        print(f"[Gateway] FK target resolution: {fk_report.summary()}")
        for unresolved in fk_report.unresolved:
            print(f"[Gateway]   unresolved FK — {unresolved}")

        # Build legacy graph first
        legacy_graph = {
            "version": 1,
            "services": {name: {"url": url} for name, url in self.services.items()},
            "entities": entities,
        }

        # Transform to new format with relation_providers and presets
        transformed_graph = transform_graph_to_new_format(legacy_graph)

        # Add websockets to transformed graph
        if websockets:
            transformed_graph["websockets"] = websockets

        # Workflows exposed per-service so the gateway `/actions` proxy
        # can do a direct (service, name) → schema lookup.
        if workflow_schemas:
            transformed_graph["workflow_schemas"] = workflow_schemas

        return transformed_graph

    async def _fetch_schema(self, client: httpx.AsyncClient, name: str, url: str) -> dict | None:
        """Fetch schema from a single service.

        distributed: HTTP-запит через переданий спільний клієнт.
        monolith: in-process виклик ASGI-застосунку сервіса (без мережі).
        """
        try:
            from .service import monolith

            if monolith.is_monolith():
                app = monolith.get_app(name)
                if app is None:
                    print(f"Warning: monolith — сервіс '{name}' не зареєстрований")
                    return None
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url=f"http://{name}"
                ) as local:
                    response = await local.get("/__schema", timeout=10.0)
            else:
                response = await client.get(f"{url}/__schema", timeout=10.0)

            if response.status_code == 200:
                return response.json()
            print(f"Warning: {name} returned {response.status_code}")
            return None
        except Exception as e:
            print(f"Warning: Could not fetch schema from {name}: {e}")
            return None

    def _save_hcl(self):
        """Save graph as HCL file."""
        try:
            hcl_content = to_hcl(self.graph)
            os.makedirs(os.path.dirname(self.hcl_output_path) or ".", exist_ok=True)
            with open(self.hcl_output_path, "w") as f:
                f.write(hcl_content)
            print(f"Supergraph saved: {self.hcl_output_path}")
        except Exception as e:
            print(f"Warning: Could not save HCL: {e}")

    async def refresh_schema(self) -> dict[str, Any]:
        """
        Refresh schema by re-discovering from all services.
        Returns the new graph and updates internal state.
        """
        print("Refreshing supergraph schema...")
        new_graph = await self._discover_schemas()

        # Check if we got entities
        entity_count = len(new_graph.get("entities", {}))
        if entity_count > 0:
            self.graph = new_graph
            self._save_hcl()
            # Update the router's graph reference so __graph and __graph.ts serve fresh data
            from supergraph.api.router import set_graph
            set_graph(new_graph)
            print(f"Schema refreshed: {entity_count} entities")
            return {"status": "ok", "entities": entity_count}
        else:
            print("Warning: Refresh returned no entities, keeping old schema")
            return {"status": "warning", "message": "No entities found, keeping old schema"}

    def _create_app(self) -> FastAPI:
        """Create FastAPI application."""
        app = FastAPI(
            title=self.title,
            description="Supergraph Gateway - JSON Query DSL",
            version="1.0.0",
        )

        # CORS
        app.add_middleware(
            CORSMiddleware,
            allow_origins=self.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        # Include supergraph router
        supergraph_router = create_supergraph_app(self.graph)
        app.include_router(supergraph_router)

        # Health check
        @app.get("/health")
        async def health():
            return {"status": "ok"}

        # HCL endpoint
        @app.get("/__graph.hcl", response_class=PlainTextResponse)
        async def graph_hcl():
            return to_hcl(self.graph)

        # Schema refresh endpoint
        @app.post("/__refresh")
        async def refresh_schema():
            """
            Manually refresh the supergraph schema by re-discovering from all services.
            Use this after services restart or when schema changes.
            """
            gateway = app.state.gateway
            result = await gateway.refresh_schema()
            return result

        # Also expose current schema info
        @app.get("/__status")
        async def schema_status():
            """Get current schema status."""
            entity_count = len(self.graph.get("entities", {}))
            service_count = len(self.graph.get("services", {}))
            return {
                "entities": entity_count,
                "services": service_count,
                "version": self.graph.get("version", 1),
            }

        # WebSocket subscriptions (auto-discovered)
        if self.graph.get("websockets") and self.redis_url:
            self._setup_websocket_federation(app)
        elif self.graph.get("websockets") and not self.redis_url:
            print("Warning: WebSocket entities found in schema but no redis_url provided. WebSocket endpoint not created.")

        # Mount playground
        if self.playground_enabled:
            mount_playground(
                app,
                path=self.playground_path,
                api_url="/query",
                graph_url="/__graph",
            )

        return app

    def _setup_websocket_federation(self, app: FastAPI):
        """Setup WebSocket federation for real-time subscriptions"""
        from .websocket import create_websocket_router
        from .api.router import get_principal

        ws_router = create_websocket_router(
            graph=self.graph,
            redis_url=self.redis_url
        )

        @app.on_event("startup")
        async def ws_startup():
            await ws_router.startup()
            websocket_count = len(self.graph.get("websockets", {}))
            print(f"WebSocket federation enabled: {websocket_count} subscription(s) discovered")

        @app.on_event("shutdown")
        async def ws_shutdown():
            await ws_router.shutdown()

        # Register as a PLAIN Starlette websocket route, NOT via FastAPI's
        # @app.websocket decorator. FastAPI's APIWebSocketRoute wraps the
        # endpoint in a dependency-solving layer that rejected the handshake
        # before accept() (every /subscribe got 403/disconnect, 0 successes
        # ever — receipt/kitchen/printforms included). A plain Starlette
        # websocket_session connects correctly (verified: connection_ack).
        from starlette.routing import WebSocketRoute

        async def websocket_endpoint(websocket: WebSocket):
            # Плейн-Starlette роут обходить FastAPI DI → dependency_overrides
            # (gateway/monolith підміняють MVP-заглушку get_principal реальним
            # token→principal білдером) тут НЕ спрацьовують самі по собі —
            # застосовуємо override вручну. Інакше КОЖНА підписка живе під
            # фейковим Principal(id=1, rc_ids=[1,2,3]) і tenant-guard ріже
            # легітимні фільтри (company_id=14 not in [1,2,3]).
            import inspect
            from types import SimpleNamespace
            from starlette.datastructures import Headers

            resolver = app.dependency_overrides.get(get_principal, get_principal)
            if inspect.signature(resolver).parameters:
                # Реальний білдер читає Authorization-header, але браузерний
                # WebSocket не вміє кастомних хедерів — клієнт шле JWT у
                # `?token=`. Синтезуємо header з query-параметра.
                raw = list(websocket.headers.raw)
                token = websocket.query_params.get("token")
                if token and not websocket.headers.get("authorization"):
                    raw.append((b"authorization", f"Bearer {token}".encode()))
                # 🪤 Shim МУСИТЬ нести `cookies`. Резолвери принципала читають
                #    не лише Authorization-header: після переходу адмінок на
                #    SSO-куку (ADR-046 P3) `gateway/auth.py` бере `pp_access`
                #    саме з `request.cookies`. Голий SimpleNamespace(headers,
                #    query_params) кидав `AttributeError` → handshake падав з
                #    500 і НЕ ВСТАВАВ ЖОДЕН WebSocket у платформі (кожен
                #    `useSubscription`, включно з accountant).
                #
                # 🔑 Браузер шле куки на WS-handshake сам (same-origin), тож
                #    реальний принципал резолвиться — сокет автентифікований
                #    так само, як звичайний HTTP-запит, без `?token=`.
                shim = SimpleNamespace(
                    headers=Headers(raw=raw),
                    query_params=websocket.query_params,
                    cookies=dict(websocket.cookies or {}),
                )
                principal = resolver(shim)
            else:
                principal = resolver()
            if inspect.isawaitable(principal):
                principal = await principal
            await ws_router.handle_connection(websocket, principal)

        # Insert a plain Starlette WebSocketRoute at the FRONT of the router so
        # it matches before any FastAPI APIWebSocketRoute wrapper.
        app.router.routes.insert(0, WebSocketRoute("/subscribe", websocket_endpoint))

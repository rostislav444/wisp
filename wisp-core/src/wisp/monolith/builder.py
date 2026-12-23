"""First-class Monolith App Builder (``create_monolith_app``)."""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any, Callable

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from ..api.router import create_supergraph_app, execute_request, get_principal
from ..iam.service import configure_module_map, configure_service_bot_scope
from ..playground import mount_playground
from ..service import monolith, monolith_backend
from ..service.db import get_engine, get_session
from ..viewsets import ModelViewSet
from ..workflows import Workflow, create_workflow_router
from .compiler import compile_monolith_graph
from .domain import DomainModule, import_domain_modules, resolve_domain_workflows
from .lifecycle import build_monolith_lifespan
from .websocket import attach_monolith_websocket


def create_monolith_app(
    domains: Sequence[DomainModule],
    *,
    title: str = "Supergraph Monolith",
    version: str = "1.0.0",
    database_url: str | None = None,
    graph_prefix: str = "",
    cors_origins: Sequence[str] | None = None,
    init_database: bool = False,
    playground: bool = True,
    playground_path: str = "/playground",
    redis_url: str | None = None,
    get_principal_override: Callable | None = None,
    rbac_modules: dict[str, str] | None = None,
    service_bot_mutations: dict | None = None,
    service_bot_workflows: set[str] | frozenset[str] | None = None,
    routers: Sequence[APIRouter] = (),
    on_startup: Sequence[Callable[[], Any]] = (),
    on_shutdown: Sequence[Callable[[], Any]] = (),
    health_path: str = "/health",
    include_iam_endpoints: bool = True,
) -> FastAPI:
    """Assemble a single FastAPI monolith application from ``DomainModule``s.

    Wires shared DB models, direct in-process ORM query/mutation execution,
    in-process workflow dispatch, signals, custom FastAPI REST routers,
    Playground, WebSockets, unified healthcheck, and auth/IAM overrides.
    """
    _configure_environment(database_url, rbac_modules, service_bot_mutations, service_bot_workflows)
    resolved_redis = redis_url or os.getenv("REDIS_URL")
    normalized_prefix = _normalize_prefix(graph_prefix)

    workflows_by_domain = _register_domains(domains, resolved_redis)
    graph, fk_report = compile_monolith_graph(domains, workflows_by_domain)

    ws_holder: dict[str, Any] = {"router": None}
    app = FastAPI(
        title=title,
        version=version,
        lifespan=build_monolith_lifespan(
            domains=domains,
            workflows_by_domain=workflows_by_domain,
            init_database=init_database,
            redis_url=resolved_redis,
            ws_holder=ws_holder,
            on_startup=on_startup,
            on_shutdown=on_shutdown,
        ),
    )

    _setup_cors(app, cors_origins)
    _mount_graph_api(app, graph, normalized_prefix, include_iam_endpoints)
    _mount_custom_routers(app, domains, routers)
    _mount_health_endpoint(app, health_path, title, domains, graph, workflows_by_domain)

    if get_principal_override is not None:
        app.dependency_overrides[get_principal] = get_principal_override

    if graph.get("websockets") and resolved_redis:
        ws_path = f"{normalized_prefix}/subscribe" if normalized_prefix else "/subscribe"
        ws_holder["router"] = attach_monolith_websocket(app, graph, resolved_redis, path=ws_path)

    if playground:
        api_url = f"{normalized_prefix}/query" if normalized_prefix else "/query"
        graph_url = f"{normalized_prefix}/__graph" if normalized_prefix else "/__graph"
        mount_playground(
            app,
            path=playground_path,
            api_url=api_url,
            graph_url=graph_url,
            title=f"{title} Playground",
        )

    app.state.graph = graph
    app.state.domains = [d.name for d in domains]
    app.state.workflows = workflows_by_domain
    app.state.fk_report = fk_report
    app.state.ws_router = ws_holder["router"]
    return app


def _configure_environment(
    database_url: str | None,
    rbac_modules: dict[str, str] | None,
    service_bot_mutations: dict | None,
    service_bot_workflows: set[str] | frozenset[str] | None,
) -> None:
    if database_url:
        os.environ["DATABASE_URL"] = database_url
    monolith.set_monolith_mode(True)
    monolith.clear()
    monolith_backend.clear()

    if rbac_modules:
        configure_module_map(rbac_modules)
    if service_bot_mutations is not None or service_bot_workflows is not None:
        configure_service_bot_scope(
            mutations=service_bot_mutations,
            workflows=service_bot_workflows,
        )


def _register_domains(
    domains: Sequence[DomainModule],
    redis_url: str | None,
) -> dict[str, dict[str, Workflow]]:
    workflows_by_domain: dict[str, dict[str, Workflow]] = {}
    for domain in domains:
        import_domain_modules(domain.models)
        import_domain_modules(domain.signals)
        if domain.rbac_module:
            configure_module_map({domain.name: domain.rbac_module})

        entity_map: dict[str, type] = {}
        events_map: dict[str, Any] = {}
        for vs in domain.viewsets:
            if isinstance(vs, type) and issubclass(vs, ModelViewSet):
                entity_name = vs.get_entity_name()
                entity_map[entity_name] = vs.model
                if getattr(vs, "events", None) is not None:
                    events_map[entity_name] = vs.events
        if entity_map:
            monolith_backend.register_entities(entity_map)
        if events_map:
            monolith_backend.register_events(events_map)

        wfs = resolve_domain_workflows(
            domain,
            redis_url=redis_url,
            get_session=get_session,
        )
        workflows_by_domain[domain.name] = wfs
        _register_workflow_subapp(domain, wfs)

    return workflows_by_domain


def _register_workflow_subapp(
    domain: DomainModule,
    workflows: dict[str, Workflow],
) -> None:
    sub_app = FastAPI(title=f"{domain.name} workflows")
    if workflows:
        sub_app.include_router(
            create_workflow_router(
                workflows,
                get_session,
                job_model=domain.workflow_jobs_model,
            )
        )
    monolith.register_app(domain.name, sub_app)


def _setup_cors(app: FastAPI, cors_origins: Sequence[str] | None) -> None:
    origins = list(cors_origins) if cors_origins is not None else [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def _mount_graph_api(
    app: FastAPI,
    graph: dict[str, Any],
    normalized_prefix: str,
    include_iam_endpoints: bool,
) -> None:
    sg_router = create_supergraph_app(graph, include_iam_endpoints=include_iam_endpoints)
    app.include_router(sg_router, prefix=normalized_prefix)
    # Expose POST /graph (or POST <prefix>) directly without trailing-slash redirect
    graph_alias = normalized_prefix or "/graph"
    app.add_api_route(graph_alias, execute_request, methods=["POST"], tags=["supergraph"])


def _mount_custom_routers(
    app: FastAPI,
    domains: Sequence[DomainModule],
    app_routers: Sequence[APIRouter],
) -> None:
    for domain in domains:
        prefix = _normalize_prefix(domain.router_prefix)
        for rtr in domain.routers:
            app.include_router(rtr, prefix=prefix)
    for rtr in app_routers:
        app.include_router(rtr)


def _mount_health_endpoint(
    app: FastAPI,
    health_path: str,
    title: str,
    domains: Sequence[DomainModule],
    graph: dict[str, Any],
    workflows_by_domain: dict[str, dict[str, Workflow]],
) -> None:
    domain_names = [d.name for d in domains]
    entity_count = len(graph.get("entities", {}))
    workflow_count = sum(len(w) for w in workflows_by_domain.values())

    @app.get(health_path, tags=["health"])
    async def monolith_health():
        db_status = "ok"
        status_code = 200
        try:
            async with get_engine().connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:
            db_status = f"error: {exc}"
            status_code = 503

        payload = {
            "status": "ok" if status_code == 200 else "degraded",
            "mode": "monolith",
            "service": title,
            "domains": domain_names,
            "entities": entity_count,
            "workflows": workflow_count,
            "database": db_status,
        }
        return JSONResponse(status_code=status_code, content=payload)


def _normalize_prefix(prefix: str) -> str:
    cleaned = (prefix or "").strip()
    if not cleaned or cleaned == "/":
        return ""
    if not cleaned.startswith("/"):
        cleaned = f"/{cleaned}"
    return cleaned.rstrip("/")

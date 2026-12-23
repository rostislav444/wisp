"""
Service app factory for Supergraph services.

Creates a pre-configured FastAPI application with:
- CORS middleware
- Health check endpoints
- Lifecycle hooks for database
- Auto-discovery of workflows and signal handlers
- Logging filter to suppress noisy healthcheck logs
"""

from __future__ import annotations


import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .database import init_db, close_db


class HealthcheckLogFilter(logging.Filter):
    """Filter out noisy healthcheck and schema endpoint logs."""

    FILTERED_PATHS = ("/__schema", "/health")

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for path in self.FILTERED_PATHS:
            if f'"{path}' in message or f" {path} " in message:
                return False
        return True


def _setup_logging_filter():
    """Add filter to uvicorn access logger to suppress healthcheck logs."""
    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.addFilter(HealthcheckLogFilter())


def create_service_app(
    service_name: str,
    *,
    on_startup: Callable | None = None,
    on_shutdown: Callable | None = None,
    init_database: bool = True,
    workflows_package: Optional[str] = None,
    workflow_jobs_model: Optional[type] = None,
    signals_modules: Optional[list[str]] = None,
    redis_url: Optional[str] = None,
) -> FastAPI:
    """
    Create a FastAPI app for a Supergraph service.

    Args:
        service_name: Name of the service (used in title and logging)
        on_startup: Additional startup hook
        on_shutdown: Additional shutdown hook
        init_database: Whether to initialize database on startup
        workflows_package: Python package name for workflow discovery (e.g. "workflows")
        workflow_jobs_model: SQLAlchemy model class derived from
            `supergraph.workflows.WorkflowJobMixin`. When provided, enables:
              - `POST /workflows/{name}?async=true` for fire-and-forget execution
              - `GET /workflows/jobs/{id}` for polling job status
              - Background AsyncWorkflowRunner running inside this service process
        signals_modules: List of modules to import for @on_event registration
        redis_url: Redis URL for events (default from REDIS_URL env)

    Returns:
        Configured FastAPI application
    """
    _redis_url = redis_url or os.getenv("REDIS_URL", "redis://redis:6379")
    _signal_listener = None
    _async_runner = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal _signal_listener, _async_runner

        # Startup
        _setup_logging_filter()
        if init_database:
            await init_db()

        # Start signal listener if handlers exist
        _signal_listener = await _start_signals(signals_modules, _redis_url)

        # Start async workflow runner if a job model is provided.
        registered_workflows = getattr(app.state, "workflows", {}) or {}
        print(
            f"[supergraph][{service_name}] lifespan startup: "
            f"workflow_jobs_model={workflow_jobs_model and workflow_jobs_model.__name__}, "
            f"workflows_count={len(registered_workflows)}",
            flush=True,
        )
        if workflow_jobs_model is not None and registered_workflows:
            _async_runner = await _start_async_runner(
                registered_workflows, workflow_jobs_model
            )

        if on_startup:
            await on_startup() if asyncio.iscoroutinefunction(on_startup) else on_startup()

        yield

        # Shutdown
        if on_shutdown:
            await on_shutdown() if asyncio.iscoroutinefunction(on_shutdown) else on_shutdown()
        if _async_runner:
            await _async_runner.stop()
        if _signal_listener:
            await _signal_listener.stop()
        if init_database:
            await close_db()

    app = FastAPI(
        title=f"{service_name.replace('_', ' ').title()} Service",
        version="1.0.0",
        lifespan=lifespan,
    )

    # Monolith bugfix (WS-2): `monolith_main.py` never runs this app's own
    # `lifespan` — it only imports `main.py` to grab `app` and mounts a
    # brand-new `gw_app` (see `Gateway._create_app`), so `_start_async_runner`
    # above never fires for ANY service in monolith mode (jobs stay PENDING
    # forever). Stashing `workflow_jobs_model`/`service_name` on `app.state`
    # lets `monolith_main.py` discover which loaded services need a runner
    # and start one explicitly, wired into `gw_app`'s startup/shutdown.
    app.state.workflow_jobs_model = workflow_jobs_model
    app.state.service_name = service_name
    # Потрібно monolith'у: він НЕ виконує lifespan сервісних app, тож про
    # signal-модулі може дізнатись лише зі стану (як і про workflow_jobs_model).
    app.state.signals_modules = list(signals_modules or [])

    # CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Monolith: на кожен запит активуємо ЦЕЙ сервіс, щоб per-service import-hook
    # резолвив `from services.X`/`models.Y` у його власний каталог. Реалізовано
    # як ЧИСТИЙ ASGI-middleware (не BaseHTTPMiddleware) — останній створює
    # task-и, що ламаються при реентрантних in-process ASGI-викликах (self-call).
    from . import monolith_import

    class _ActivateServiceMiddleware:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return
            token = monolith_import.activate(service_name)
            try:
                await self.app(scope, receive, send)
            finally:
                monolith_import.reset(token)

    app.add_middleware(_ActivateServiceMiddleware)

    # Health check endpoint
    @app.get("/health")
    async def health_check():
        return {"status": "ok", "service": service_name}

    # Mount workflows if package specified
    if workflows_package:
        _mount_workflows(app, workflows_package, _redis_url, workflow_jobs_model, service_name)

    return app


def _mount_workflows(
    app: FastAPI,
    package_name: str,
    redis_url: str,
    workflow_jobs_model: Optional[type] = None,
    service_name: Optional[str] = None,
):
    """Discover and mount workflow endpoints.

    Discovered workflows are also stashed on `app.state.workflows` so
    that the service's /__schema handler can include them in its
    response (see `get_service_schema(viewsets, workflows=...)`).

    When `workflow_jobs_model` is provided, the router additionally exposes
    `?async=true` and `/jobs/{id}` endpoints.
    """
    logger = logging.getLogger(__name__)
    # Default to empty dict so downstream code can always read
    # app.state.workflows without guarding attribute presence.
    app.state.workflows = {}
    try:
        from supergraph.workflows import discover_workflows, create_workflow_router
        from .database import get_session

        # distributed: workflows у CWD/<package>. monolith: у каталозі сервіса
        # (CWD = backend root, спільний), беремо з реєстру monolith_import.
        from . import monolith_import

        svc_dir = monolith_import._SERVICE_DIRS.get(service_name) if service_name else None
        if svc_dir is not None:
            workflows_path = str(Path(svc_dir) / package_name.replace(".", "/"))
        else:
            workflows_path = str(Path.cwd() / package_name.replace(".", "/"))
        workflows = discover_workflows(workflows_path, package_name, redis_url)

        # WS-2: сповіщаємо кожен workflow про job_model/get_session ПІСЛЯ
        # discovery (обидва відомі лише тут) — потрібно для
        # `Workflow.report_progress()`, яка сама пише коротку транзакцію в
        # WorkflowJob (дзеркалить AsyncWorkflowRunner._mark_completed).
        # No-op (job_model=None) для сервісів без async-runner — report_progress
        # лишається тихим no-op на запис у БД, публікація в redis все одно working.
        for wf in workflows.values():
            wf.configure(
                redis_url=redis_url,
                job_model=workflow_jobs_model,
                get_session=get_session,
                service_name=service_name,
            )

        if workflows:
            router = create_workflow_router(
                workflows, get_session, job_model=workflow_jobs_model
            )
            app.include_router(router)
            app.state.workflows = workflows
            logger.info(
                f"Mounted {len(workflows)} workflows: "
                f"{', '.join(workflows.keys())}"
                + (" (async-enabled)" if workflow_jobs_model else "")
            )
    except Exception as e:
        logger.warning(f"Failed to mount workflows: {e}")


async def _start_async_runner(workflows: dict, job_model: type):
    """Spin up the supergraph AsyncWorkflowRunner.

    Runs as a single asyncio task inside this service process. Background
    polling-loop tick = 1s; orphaned RUNNING jobs > 15min get marked FAILED
    on startup (recovery from container restart).
    """
    try:
        from supergraph.workflows import AsyncWorkflowRunner
        from .database import get_session

        runner = AsyncWorkflowRunner(
            workflows=workflows,
            get_session=get_session,
            job_model=job_model,
        )
        await runner.start()
        print(
            f"[supergraph] AsyncWorkflowRunner started: "
            f"{len(workflows)} workflows, job_model={job_model.__name__}",
            flush=True,
        )
        return runner
    except Exception as e:
        import traceback
        print(
            f"[supergraph] Failed to start async workflow runner: {e}\n"
            f"{traceback.format_exc()}",
            flush=True,
        )
        return None


async def _start_signals(
    modules: Optional[list[str]],
    redis_url: str,
):
    """Import signal modules and start listener if handlers found."""
    logger = logging.getLogger(__name__)
    if not modules:
        return None

    # Import modules to trigger @on_event registration
    import importlib
    for mod_name in modules:
        try:
            importlib.import_module(mod_name)
        except Exception as e:
            logger.warning(f"Failed to import signal module '{mod_name}': {e}")

    from supergraph.signals import all_channels, get_handlers, SignalListener
    channels = all_channels()
    if not channels:
        return None

    try:
        from .database import get_session
        listener = SignalListener(redis_url=redis_url, get_session=get_session)
        await listener.start(channels, get_handlers)
        return listener
    except Exception as e:
        logger.warning(f"Failed to start signal listener: {e}")
        return None

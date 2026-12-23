"""Unified FastAPI lifespan manager for Supergraph monolith applications."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Sequence
from contextlib import asynccontextmanager
from typing import Any, Callable

from fastapi import FastAPI

from ..service.database import init_db
from ..service.db import close_engines, get_session
from ..workflows import Workflow
from .domain import DomainModule

logger = logging.getLogger(__name__)


def build_monolith_lifespan(
    *,
    domains: Sequence[DomainModule],
    workflows_by_domain: dict[str, dict[str, Workflow]],
    init_database: bool,
    redis_url: str | None,
    ws_holder: dict[str, Any],
    on_startup: Sequence[Callable[[], Any]],
    on_shutdown: Sequence[Callable[[], Any]],
):
    """Build a unified async lifespan context manager for the monolith app."""
    startup_hooks: list[Callable[[], Any]] = []
    shutdown_hooks: list[Callable[[], Any]] = []
    for domain in domains:
        startup_hooks.extend(domain.on_startup)
        shutdown_hooks.extend(domain.on_shutdown)
    startup_hooks.extend(on_startup)
    shutdown_hooks.extend(on_shutdown)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runners = []
        signal_listener = None

        if init_database:
            await init_db()

        runners = await _start_workflow_runners(domains, workflows_by_domain)
        signal_listener = await _start_signal_listener(redis_url)
        ws_router = ws_holder.get("router")
        if ws_router is not None:
            await ws_router.startup()

        for hook in startup_hooks:
            await _invoke_hook(hook)

        try:
            yield
        finally:
            for hook in reversed(shutdown_hooks):
                await _invoke_hook(hook)
            ws_router = ws_holder.get("router")
            if ws_router is not None:
                await ws_router.shutdown()
            if signal_listener is not None:
                await signal_listener.stop()
            for runner in runners:
                await runner.stop()
            await close_engines()

    return lifespan


async def _invoke_hook(hook: Callable[[], Any]) -> None:
    result = hook()
    if inspect.isawaitable(result):
        await result


async def _start_workflow_runners(
    domains: Sequence[DomainModule],
    workflows_by_domain: dict[str, dict[str, Workflow]],
) -> list[Any]:
    from ..workflows import AsyncWorkflowRunner

    runners = []
    for domain in domains:
        wfs = workflows_by_domain.get(domain.name, {})
        if domain.workflow_jobs_model is None or not wfs:
            continue
        runner = AsyncWorkflowRunner(
            workflows=wfs,
            get_session=get_session,
            job_model=domain.workflow_jobs_model,
        )
        await runner.start()
        runners.append(runner)
    return runners


async def _start_signal_listener(redis_url: str | None):
    if not redis_url:
        return None
    from ..signals import SignalListener, all_channels, get_handlers

    channels = all_channels()
    if not channels:
        return None
    try:
        listener = SignalListener(redis_url=redis_url, get_session=get_session)
        await listener.start(channels, get_handlers)
        return listener
    except Exception as exc:  # pragma: no cover
        logger.warning("SignalListener startup skipped: %s", exc)
        return None

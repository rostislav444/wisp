"""Workflow action and async job proxy endpoints."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from ...iam.service import evaluate_workflow_shield
from ...runtime.context import Principal
from ...runtime.service_client import ServiceClient
from .state import get_graph, get_principal, get_service_client, router

logger = logging.getLogger(__name__)

_FORWARDED_HEADERS = (
    "authorization",
    "x-actor-user-id",
    "x-correlation-id",
    "x-request-id",
    "traceparent",
    "tracestate",
)


@router.get("/actions/{service}/jobs/{job_id}")
@router.get("/workflow/{service}/jobs/{job_id}")
async def proxy_workflow_job(
    service: str,
    job_id: int,
    request: Request,
    graph: dict = Depends(get_graph),
    client: ServiceClient = Depends(get_service_client),
) -> Any:
    """Proxy ``GET /workflow/{service}/jobs/{id}`` to the owning service."""
    service_url = _resolve_service_url(graph, service)
    status_code, payload = await client.fetch_workflow_job(
        service_url=service_url,
        job_id=job_id,
        headers=_extract_forwarded_headers(request),
    )
    if status_code >= 400:
        return JSONResponse(status_code=status_code, content=payload)
    return payload


@router.post("/actions/{service}/{workflow_name}")
@router.post("/workflow/{service}/{workflow_name}")
async def proxy_workflow(
    service: str,
    workflow_name: str,
    request: Request,
    graph: dict = Depends(get_graph),
    client: ServiceClient = Depends(get_service_client),
    principal: Principal = Depends(get_principal),
) -> Any:
    """Proxy ``POST /actions/{service}/{name}`` to the owning service."""
    service_url = _resolve_service_url(graph, service)
    _check_workflow_shield(principal, service, workflow_name, graph)

    try:
        body = await request.json()
    except Exception:
        body = {}

    status_code, payload = await client.run_workflow(
        service_url=service_url,
        workflow_name=workflow_name,
        input=body,
        headers=_extract_forwarded_headers(request),
        params=dict(request.query_params),
    )
    if status_code >= 400:
        return JSONResponse(status_code=status_code, content=payload)
    return payload


def _resolve_service_url(graph: dict, service: str) -> str:
    services = graph.get("services") or {}
    service_def = services.get(service)
    if not service_def:
        available = ", ".join(services.keys()) or "(none)"
        raise HTTPException(
            status_code=404,
            detail=f"Service '{service}' not found. Available: {available}",
        )
    service_url = service_def.get("url") if isinstance(service_def, dict) else None
    if not service_url:
        raise HTTPException(
            status_code=500,
            detail=f"Service '{service}' has no URL configured in the graph",
        )
    return service_url


def _extract_forwarded_headers(request: Request) -> dict[str, str]:
    forwarded: dict[str, str] = {}
    for header_name in _FORWARDED_HEADERS:
        value = request.headers.get(header_name)
        if value:
            forwarded[header_name] = value
    return forwarded


def _check_workflow_shield(
    principal: Principal,
    service: str,
    workflow_name: str,
    graph: dict,
) -> None:
    wf_shield = evaluate_workflow_shield(principal, service, workflow_name, graph)
    if not wf_shield.allow:
        logger.warning(
            "[RBAC-shield] DENY user=%s roles=%s workflow=%s/%s module=%s "
            "company=%s code=%s reason=%s",
            getattr(principal, "id", None),
            getattr(principal, "roles", None),
            service,
            workflow_name,
            wf_shield.module,
            (principal.extra or {}).get("company_ids"),
            wf_shield.code,
            wf_shield.reason,
        )
        raise HTTPException(
            status_code=403,
            detail={"error": wf_shield.message, "code": wf_shield.code},
        )

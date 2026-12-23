"""
FastAPI router for workflow endpoints.

Mounts at /workflows/ on the service app. Provides:

  GET  /workflows/                — list available workflows (name + description +
                                     whether input/output schemas are declared)
  GET  /workflows/__schema        — full machine-readable schema (name, description,
                                     JSON Schema for input/output) per workflow
  GET  /workflows/{name}/schema   — same as above, scoped to one workflow
  POST /workflows/{name}          — execute workflow synchronously; body is validated
                                     against `input_schema` when declared (422 on failure)
  POST /workflows/{name}?async=true
                                  — enqueue workflow for background execution; returns
                                     {job_id, status: "PENDING"} immediately (HTTP 202).
                                     Only available when `job_model` is provided to
                                     `create_workflow_router(...)`.
  GET  /workflows/jobs/{id}       — fetch async job status/result.

Execution contract (sync path):
- Workflows with `input_schema` receive a Pydantic model in `execute()`.
- Workflows without schema receive the raw dict (legacy behaviour).
- Output is validated against `output_schema` when declared; errors surface
  through WorkflowResult.error_kind (the HTTP response is still 200 with
  success=False so the caller sees the validation detail).
- Pure validation failures on input return HTTP 422 with the pydantic error
  list. Execution exceptions produce WorkflowResult(success=False) with HTTP 200.

Execution contract (async path):
- Input validation runs synchronously BEFORE enqueueing — invalid input fails
  fast with HTTP 422 (caller knows immediately, no orphaned PENDING jobs).
- On success, returns HTTP 202 with the WorkflowJob row payload.
- Background runner picks up the job, runs Workflow.run(), writes status/
  result back into the same row. Caller polls `GET /workflows/jobs/{id}` or
  uses the supergraph `WorkflowJob` entity through `/query`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Callable, Optional, Type

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.future import select

from .base import Workflow, WorkflowResult
from .async_runner import (
    JOB_STATUS_PENDING,
)

logger = logging.getLogger(__name__)


def _json_sanitize(value: Any) -> Any:
    """Strip non-JSON-serializable values out of a pydantic error list.

    Pydantic puts the *invalid* input verbatim into each error item's
    `input` field. When the input is a Decimal / date / UUID (common
    for accounting schemas) starlette's HTTPException renderer blows
    up with `TypeError: Object of type Decimal is not JSON
    serializable`. Round-tripping through `json.dumps(..., default=str)`
    coerces exotic types to strings without changing the validation
    error shape.
    """
    return json.loads(json.dumps(value, default=str))


def _serialize_job(job) -> dict[str, Any]:
    """Turn a WorkflowJob row into a JSON-safe dict for HTTP responses."""
    return {
        "id": job.id,
        "workflow_name": job.workflow_name,
        "status": job.status,
        "input_payload": job.input_payload,
        "result": job.result,
        "progress_done": getattr(job, "progress_done", None),
        "progress_total": getattr(job, "progress_total", None),
        "progress_note": getattr(job, "progress_note", None),
        "error": job.error,
        "error_kind": job.error_kind,
        "error_details": job.error_details,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "created_by": job.created_by,
    }


def create_workflow_router(
    workflows: dict[str, Workflow],
    get_session: Callable,
    job_model: Optional[Type] = None,
) -> APIRouter:
    """
    Create FastAPI router with workflow endpoints.

    Args:
        workflows: Dict of workflow_name → Workflow instance.
        get_session: Async session dependency (from service DB config).
        job_model: Optional WorkflowJob SQLAlchemy model. When provided,
            `?async=true` and `/jobs/{id}` endpoints become available.

    Returns:
        FastAPI APIRouter mounted at /workflows.
    """
    router = APIRouter(prefix="/workflows", tags=["workflows"])

    # ------------------------------------------------------------------
    # Discovery endpoints
    # ------------------------------------------------------------------

    @router.get("/")
    async def list_workflows() -> list[dict[str, Any]]:
        """List available workflows in this service."""
        return [
            {
                "name": wf.name,
                "description": wf.description,
                "has_input_schema": wf.input_schema is not None,
                "has_output_schema": wf.output_schema is not None,
                "async_supported": job_model is not None,
            }
            for wf in workflows.values()
        ]

    @router.get("/__schema")
    async def workflows_schema() -> dict[str, Any]:
        """Machine-readable schema of every workflow in this service.

        Shape:
            {
                "workflows": {
                    "fiscal_period.close": {
                        "name": ..., "description": ...,
                        "input_schema": { ...JSON Schema... },
                        "output_schema": { ...JSON Schema... }
                    },
                    ...
                },
                "async_supported": true|false
            }
        Missing `input_schema` / `output_schema` keys mean the workflow uses
        legacy untyped dict I/O.
        """
        return {
            "workflows": {
                wf.name: wf.__class__.to_schema_def()
                for wf in workflows.values()
            },
            "async_supported": job_model is not None,
        }

    @router.get("/{workflow_name}/schema")
    async def workflow_schema(workflow_name: str) -> dict[str, Any]:
        """JSON Schema for a single workflow (input + output + metadata)."""
        if workflow_name == "jobs":
            # `/jobs/{id}` route would otherwise be shadowed by `/{name}/schema`
            # when a caller accidentally GETs `/workflows/jobs/schema`.
            raise HTTPException(status_code=404, detail="Use GET /workflows/jobs/{id}")
        wf = workflows.get(workflow_name)
        if not wf:
            available = ", ".join(workflows.keys()) or "(none)"
            raise HTTPException(
                status_code=404,
                detail=f"Workflow '{workflow_name}' not found. Available: {available}",
            )
        return wf.__class__.to_schema_def()

    # ------------------------------------------------------------------
    # Async job retrieval (only if job_model provided)
    # ------------------------------------------------------------------

    if job_model is not None:

        @router.get("/jobs/{job_id}")
        async def get_job(job_id: int, session=Depends(get_session)) -> dict[str, Any]:
            """Fetch async workflow job by id."""
            stmt = select(job_model).where(job_model.id == job_id)
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"WorkflowJob {job_id} not found",
                )
            return _serialize_job(row)

    # ------------------------------------------------------------------
    # Execution endpoint
    # ------------------------------------------------------------------

    @router.post("/{workflow_name}")
    async def execute_workflow(
        workflow_name: str,
        body: dict[str, Any] = {},
        session=Depends(get_session),
        async_: bool = Query(False, alias="async"),
        initiated_by: Optional[str] = Query(None, alias="initiated_by"),
    ):
        """Execute a workflow by name.

        The body accepts two equivalent shapes:
          - {"input": {...fields...}} — explicit wrapper (old convention)
          - {...fields...}            — bare payload

        When the workflow declares `input_schema`, the fields are validated
        against it before `execute()` is called (sync) or `WorkflowJob` is
        created (async). A validation failure is returned as HTTP 422 with the
        pydantic error list, matching FastAPI's standard convention.

        With `?async=true`, response is HTTP 202 with the WorkflowJob row;
        execution happens in background.
        """
        wf = workflows.get(workflow_name)
        if not wf:
            available = ", ".join(workflows.keys()) or "(none)"
            raise HTTPException(
                status_code=404,
                detail=f"Workflow '{workflow_name}' not found. Available: {available}",
            )

        # Accept both the old `{"input": {...}}` wrapper and the bare payload.
        if isinstance(body, dict) and "input" in body and len(body) == 1:
            input_data = body["input"]
        else:
            input_data = body

        # Async path — enqueue and return immediately.
        if async_:
            if job_model is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Service does not support async workflow execution: "
                        f"no workflow_jobs_model configured."
                    ),
                )

            # Validate input synchronously BEFORE creating job, so caller learns
            # about bad input immediately without an orphaned PENDING row.
            if wf.input_schema is not None:
                try:
                    wf.input_schema.model_validate(
                        input_data if isinstance(input_data, dict) else dict(input_data)
                    )
                except ValidationError as e:
                    raise HTTPException(
                        status_code=422,
                        detail=_json_sanitize({
                            "workflow": workflow_name,
                            "error": "Input validation failed",
                            "errors": e.errors(),
                        }),
                    )

            # Create the job row.
            try:
                job = job_model(
                    workflow_name=workflow_name,
                    status=JOB_STATUS_PENDING,
                    input_payload=_json_sanitize(input_data),
                    created_by=initiated_by,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
                session.add(job)
                await session.commit()
                await session.refresh(job)
            except Exception as e:
                await session.rollback()
                logger.exception(
                    f"Failed to enqueue workflow '{workflow_name}': {e}"
                )
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to enqueue workflow: {e}",
                )

            return JSONResponse(
                status_code=202,
                content=_serialize_job(job),
            )

        # Sync path — execute in this request.
        result = await wf.run(input_data, session)

        # Input-validation failures should surface as 422, in line with
        # how the rest of the FastAPI ecosystem handles bad input.
        if not result.success and result.error_kind == "validation_input":
            raise HTTPException(
                status_code=422,
                detail=_json_sanitize({
                    "workflow": workflow_name,
                    "error": result.error,
                    "errors": result.error_details,
                }),
            )

        # 🔑 ПОЛОМКА має бути видимою ЗЗОВНІ. Доти воркфлоу, що впав, віддавав
        # HTTP 200 з `success: false` — тобто ані nginx, ані монітор, ані
        # аптайм-чек не бачили, що сервіс ламається; дізнавався про це лише
        # той, хто клікнув. Тепер справжнє падіння — це 5xx.
        #
        # 🪤 Тіло лишається ТИМ САМИМ конвертом `WorkflowResult`, а не
        # `{"detail": ...}` від `HTTPException`. Крос-сервісні викликачі
        # (`_gateway_action` у accounting/projects/logistics) читають
        # `resp.json()["success"]` НЕ дивлячись на статус — віддати їм інше
        # тіло означало б, що падіння прочитається як успіх.
        #
        # ВІДМОВА (`refused`) лишається 200: це нормальна відповідь домену, і
        # робити з неї 5xx означало б знову змішати дві різні події.
        if not result.success and result.error_kind == "exception":
            return JSONResponse(
                status_code=500,
                content=_json_sanitize(result.model_dump()),
            )

        return result

    return router


__all__ = ["create_workflow_router"]

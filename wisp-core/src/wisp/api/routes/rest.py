"""REST-style entity CRUD endpoints (/entity/{entity})."""

from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import Depends, HTTPException, Query, Request

from ...core.errors import IAMError
from ...core.request_parser import EntityMutation, EntityQuery
from ...runtime.context import Principal
from .authz import _authorize_mutation
from .execution import _execute_queries
from .state import get_graph, get_mutation_executor, get_principal, router


@router.get("/entity/{entity}")
async def rest_query(
    entity: str,
    filters: Optional[str] = Query(None, description="JSON filters"),
    fields: Optional[str] = Query(None, description="JSON array of fields"),
    order: Optional[str] = Query(None, description="JSON array of order fields"),
    limit: Optional[int] = Query(None, description="Limit results"),
    offset: Optional[int] = Query(0, description="Offset results"),
    graph: dict = Depends(get_graph),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """REST-style query endpoint."""
    _ensure_entity_exists(entity, graph)
    entity_query = EntityQuery(
        entity=entity,
        filters=json.loads(filters) if filters else {},
        fields=json.loads(fields) if fields else None,
        order=json.loads(order) if order else None,
        limit=limit,
        offset=offset,
        relations={},
    )
    results = await _execute_queries({entity: entity_query}, graph, principal)
    return {"data": results.get(entity)}


@router.post("/entity/{entity}")
async def rest_create(
    entity: str,
    request: Request,
    graph: dict = Depends(get_graph),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """REST-style create endpoint."""
    result = await _run_rest_mutation(entity, "create", request, graph, principal)
    return {"data": {entity: result.data}, "success": result.success}


@router.patch("/entity/{entity}")
async def rest_update(
    entity: str,
    request: Request,
    graph: dict = Depends(get_graph),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """REST-style partial update endpoint."""
    result = await _run_rest_mutation(entity, "update", request, graph, principal)
    return {"data": {entity: result.data}, "success": result.success, "count": result.count}


@router.put("/entity/{entity}")
async def rest_rewrite(
    entity: str,
    request: Request,
    graph: dict = Depends(get_graph),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """REST-style full replace endpoint."""
    result = await _run_rest_mutation(entity, "rewrite", request, graph, principal)
    return {"data": {entity: result.data}, "success": result.success, "count": result.count}


@router.delete("/entity/{entity}")
async def rest_delete(
    entity: str,
    request: Request,
    graph: dict = Depends(get_graph),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """REST-style delete endpoint."""
    result = await _run_rest_mutation(entity, "delete", request, graph, principal)
    return {"data": {entity: {"deleted": result.count}}, "success": result.success}


def _ensure_entity_exists(entity: str, graph: dict) -> None:
    if entity not in graph.get("entities", {}):
        raise HTTPException(
            status_code=404,
            detail={"error": f"Entity '{entity}' not found"},
        )


async def _run_rest_mutation(
    entity: str,
    operation: str,
    request: Request,
    graph: dict,
    principal: Principal,
):
    _ensure_entity_exists(entity, graph)
    body = await request.json()
    mutation = EntityMutation(
        entity=entity,
        operation=operation,
        data={} if operation == "delete" else body.get("data", {}),
        filters={} if operation == "create" else body.get("filters", {}),
        response=None if operation == "delete" else body.get("response"),
    )
    try:
        await _authorize_mutation(mutation, graph, principal)
    except IAMError as e:
        raise HTTPException(
            status_code=403,
            detail={"error": str(e), "code": getattr(e, "code", "rbac_forbidden")},
        )
    return await get_mutation_executor().execute(mutation)

"""Unified query, mutation, and transaction execution endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request

from ...core.errors import ExecutionError, IAMError, ServiceError, ValidationError
from ...core.query_types import JSONQuery, MutationResult, TransactionResult
from ...core.request_parser import EntityQuery, RequestParser
from ...core.validator import QueryValidator
from ...iam.guard import filter_masked_fields, filter_masked_relations, inject_guards
from ...iam.service import iam_service
from ...runtime.assembler import ResponseAssembler
from ...runtime.context import ExecutionContext, Principal
from ...runtime.executor import PlanExecutor
from ...runtime.planner import QueryPlanner
from ...runtime.transaction_executor import TransactionExecutor
from .authz import _authorize_mutation
from .state import (
    get_graph,
    get_mutation_executor,
    get_principal,
    get_service_client,
    router,
)

_WRITE_OPS = ("create", "get_or_create", "update", "rewrite", "delete")


@router.post("/")
@router.post("/query")
async def execute_request(
    request: Request,
    graph: dict = Depends(get_graph),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """Unified endpoint for queries, mutations, and transactions."""
    body = await request.json()
    parser = RequestParser(set(graph.get("entities", {}).keys()), graph=graph)
    try:
        parsed = parser.parse(body)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail={"error": str(e)})

    response: dict[str, Any] = {}
    if parsed.queries:
        query_results = await _execute_queries(parsed.queries, graph, principal)
        if len(parsed.queries) == 1 and not parsed.has_mutations():
            entity = next(iter(parsed.queries.keys()))
            return {"data": query_results.get(entity)}
        response["query"] = query_results

    if parsed.mutations:
        mutation_results = await _execute_mutations(parsed.mutations, graph, principal)
        response["mutations"] = [r.model_dump() for r in mutation_results]

    if parsed.transaction:
        tx_result = await _execute_transaction(parsed.transaction, graph, principal)
        response["transaction"] = tx_result.model_dump()

    return response


async def _execute_queries(
    queries: dict[str, EntityQuery],
    graph: dict,
    principal: Principal,
) -> dict[str, Any]:
    results = {}
    for entity, eq in queries.items():
        json_query = JSONQuery(
            action="query",
            entity=entity,
            filters=eq.filters,
            select={
                "fields": eq.fields or [],
                "order": eq.order or [],
                "limit": eq.limit,
                "offset": eq.offset,
                "relations": {
                    name: _entity_query_to_selection(rel)
                    for name, rel in eq.relations.items()
                },
                "expand": {
                    name: {"fields": exp.fields, "include_inactive": exp.include_inactive}
                    for name, exp in eq.expand.items()
                },
                "inline": {
                    name: _entity_query_to_selection(inl)
                    for name, inl in eq.inline.items()
                },
                "aggregate": eq.aggregate,
                "group_by": eq.group_by,
                "include_inactive": eq.include_inactive,
            },
        )
        results[entity] = await _execute_single_query(json_query, graph, principal)
    return results


def _entity_query_to_selection(eq: EntityQuery) -> dict:
    return {
        "fields": eq.fields or [],
        "filters": eq.filters,
        "order": eq.order or [],
        "limit": eq.limit,
        "offset": eq.offset,
        "relations": {
            name: _entity_query_to_selection(rel)
            for name, rel in eq.relations.items()
        },
        "expand": {name: exp.fields for name, exp in eq.expand.items()},
        "inline": {
            name: _entity_query_to_selection(inl)
            for name, inl in eq.inline.items()
        },
    }


async def _execute_single_query(
    query: JSONQuery,
    graph: dict,
    principal: Principal,
) -> dict[str, Any]:
    validator = QueryValidator(graph)
    errors, normalized_query = validator.validate_and_normalize(query)
    if errors:
        raise HTTPException(status_code=400, detail={"errors": errors})
    if normalized_query is None:
        raise HTTPException(status_code=400, detail={"errors": ["Validation failed"]})

    iam_response = await _check_read_access(principal, query, graph)
    steps = QueryPlanner(graph).plan(normalized_query)
    steps = inject_guards(steps, iam_response, graph, principal)
    steps = filter_masked_fields(steps, iam_response)
    steps = filter_masked_relations(steps, iam_response)

    results = await _run_plan_steps(steps, graph, principal)
    return ResponseAssembler().assemble(steps=steps, results=results).get("data")


async def _check_read_access(principal: Principal, query: JSONQuery, graph: dict):
    try:
        iam_response = await iam_service.check_access(
            principal=principal,
            action=query.action,
            entity=query.entity,
            graph=graph,
        )
        if not iam_response.allow:
            raise IAMError("Access denied")
        return iam_response
    except IAMError as e:
        raise HTTPException(
            status_code=403,
            detail={"error": str(e), "code": getattr(e, "code", "rbac_forbidden")},
        )


async def _run_plan_steps(steps, graph: dict, principal: Principal):
    try:
        context = ExecutionContext(graph=graph, principal=principal)
        return await PlanExecutor(get_service_client()).execute(steps, context)
    except ServiceError as e:
        raise HTTPException(
            status_code=502,
            detail={"error": f"Service error: {e.service}", "message": str(e)},
        )
    except ExecutionError as e:
        raise HTTPException(
            status_code=500,
            detail={"error": "Execution error", "step": e.step_id, "message": str(e)},
        )


async def _execute_mutations(
    mutations: list,
    graph: dict,
    principal: Principal,
) -> list[MutationResult]:
    executor = get_mutation_executor()
    results = []
    for mutation in mutations:
        try:
            await _authorize_mutation(mutation, graph, principal)
        except IAMError as e:
            raise HTTPException(
                status_code=403,
                detail={"error": str(e), "code": getattr(e, "code", "rbac_forbidden")},
            )
        results.append(await executor.execute(mutation))
    return results


async def _execute_transaction(
    transaction,
    graph: dict,
    principal: Principal,
) -> TransactionResult:
    tx_executor = TransactionExecutor(get_mutation_executor())
    for step in getattr(transaction, "steps", []) or []:
        if getattr(step, "operation", None) in _WRITE_OPS:
            try:
                await _authorize_mutation(step, graph, principal)
            except IAMError as e:
                raise HTTPException(
                    status_code=403,
                    detail={"error": str(e), "code": getattr(e, "code", "rbac_forbidden")},
                )
    return await tx_executor.execute(transaction)

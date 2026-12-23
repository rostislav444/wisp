"""FastAPI router facade for Supergraph API.

Assembles modular route handlers from ``supergraph.api.routes`` while
preserving all historical imports from ``supergraph.api.router``.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter

from ..core.errors import ExecutionError, IAMError, ServiceError, ValidationError
from .routes import authz, execution, introspection, rest, state, workflows
from .routes.authz import _authorize_mutation
from .routes.execution import (
    _entity_query_to_selection,
    _execute_mutations,
    _execute_queries,
    _execute_single_query,
    _execute_transaction,
    execute_request,
)
from .routes.introspection import (
    get_entity_schema,
    get_graph_endpoint,
    get_graph_hcl,
    get_graph_typescript,
    get_workflows_schema,
)
from .routes.rest import rest_create, rest_delete, rest_query, rest_rewrite, rest_update
from .routes.state import (
    get_graph,
    get_mutation_executor,
    get_principal,
    get_service_client,
    router,
    set_graph,
)
from .routes.workflows import proxy_workflow, proxy_workflow_job

logger = logging.getLogger(__name__)
_iam_router_included = False


def create_supergraph_app(
    graph: dict,
    *,
    include_iam_endpoints: bool = True,
) -> APIRouter:
    """Create and configure the Supergraph API router (idempotent)."""
    global _iam_router_included
    set_graph(graph)

    if include_iam_endpoints and not _iam_router_included:
        try:
            from .iam_endpoints import router as iam_router

            router.include_router(iam_router)
            _iam_router_included = True
            logger.debug("IAM endpoints registered")
        except Exception as exc:  # pragma: no cover
            logger.warning("IAM endpoints not available: %s", exc)

    return router


__all__ = [
    "router",
    "set_graph",
    "get_graph",
    "get_service_client",
    "get_mutation_executor",
    "get_principal",
    "create_supergraph_app",
    "get_entity_schema",
    "get_graph_endpoint",
    "get_graph_hcl",
    "get_graph_typescript",
    "get_workflows_schema",
    "proxy_workflow",
    "proxy_workflow_job",
    "execute_request",
    "rest_query",
    "rest_create",
    "rest_update",
    "rest_rewrite",
    "rest_delete",
    "_authorize_mutation",
    "_execute_queries",
    "_execute_single_query",
    "_execute_mutations",
    "_execute_transaction",
    "_entity_query_to_selection",
    "ExecutionError",
    "IAMError",
    "ServiceError",
    "ValidationError",
    "authz",
    "execution",
    "introspection",
    "rest",
    "state",
    "workflows",
]

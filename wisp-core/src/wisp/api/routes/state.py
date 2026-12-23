"""Shared state and FastAPI dependencies for the Supergraph API router."""

from __future__ import annotations

from fastapi import APIRouter

from ...runtime.context import Principal
from ...runtime.mutation_executor import MutationExecutor
from ...runtime.service_client import ServiceClient

router = APIRouter()

_graph: dict | None = None
_service_client: ServiceClient | None = None
_mutation_executor: MutationExecutor | None = None


def set_graph(graph: dict) -> None:
    """Set the compiled graph schema for the API."""
    global _graph, _mutation_executor
    _graph = graph
    _mutation_executor = MutationExecutor(graph)


def get_graph() -> dict:
    """Return the active graph schema."""
    if _graph is None:
        raise RuntimeError("Graph not initialized. Call set_graph() first.")
    return _graph


def get_service_client() -> ServiceClient:
    """Get or create the HTTP/ASGI service client."""
    global _service_client
    if _service_client is None:
        _service_client = ServiceClient(timeout=180.0)
    return _service_client


def get_mutation_executor() -> MutationExecutor:
    """Return the active mutation executor."""
    if _mutation_executor is None:
        raise RuntimeError("Mutation executor not initialized. Call set_graph() first.")
    return _mutation_executor


async def get_principal() -> Principal:
    """Return the default authenticated principal.

    Override via ``app.dependency_overrides[get_principal]`` in production.
    """
    return Principal(id=1, roles=["user"])

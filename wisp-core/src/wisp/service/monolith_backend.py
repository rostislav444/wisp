"""Direct in-process ORM executor for monolith mode (zero HTTP/ASGI hops)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..monolith.sync_exec import _publish_event_sync, mutate_sync, query_sync

if TYPE_CHECKING:  # pragma: no cover
    from ..core.query_types import (
        InternalMutationResponse,
        InternalQueryRequest,
        InternalQueryResponse,
    )
    from ..messaging.events import EventConfig

_ENTITY_MAP: dict[str, type] = {}
_EVENTS_MAP: dict[str, EventConfig] = {}


def register_entities(entity_map: dict[str, type]) -> None:
    """Register entity_name -> SQLAlchemy model mappings for direct execution."""
    _ENTITY_MAP.update(entity_map)


def register_events(events_map: dict[str, EventConfig]) -> None:
    """Register entity_name -> EventConfig mappings for mutation event publishing."""
    _EVENTS_MAP.update(events_map)


def registered_entities() -> list[str]:
    """Return list of registered monolith entity names."""
    return list(_ENTITY_MAP.keys())


def clear() -> None:
    """Clear registered entities and event configs (used when re-initializing monoliths)."""
    _ENTITY_MAP.clear()
    _EVENTS_MAP.clear()


def _model_for(entity: str):
    model = _ENTITY_MAP.get(entity)
    if model is None:
        from ..core.errors import ServiceError

        raise ServiceError(
            service="monolith",
            status_code=400,
            message=f"monolith: unknown entity '{entity}'. Available: {list(_ENTITY_MAP)[:20]}",
        )
    return model


async def query(request: InternalQueryRequest) -> InternalQueryResponse:
    """Execute an internal query directly via SQLAlchemy ORM on the shared DB."""
    from .db import get_session
    from .internal_api import InternalRouter

    model = _model_for(request.entity)
    async for session in get_session():
        handler = InternalRouter(model, get_session)
        return await handler._handle_query(request, session)


async def mutate(operation: str, request) -> InternalMutationResponse:
    """Execute an internal mutation directly via SQLAlchemy ORM on the shared DB."""
    from .db import get_session
    from .internal_api import InternalRouter

    model = _model_for(request.entity)
    events = _EVENTS_MAP.get(request.entity)
    async for session in get_session():
        handler = InternalRouter(model, get_session, events=events, entity_name=request.entity)
        method = {
            "create": handler._handle_create,
            "update": handler._handle_update,
            "rewrite": handler._handle_rewrite,
            "delete": handler._handle_delete,
        }[operation]
        return await method(request, session)


__all__ = [
    "_ENTITY_MAP",
    "_EVENTS_MAP",
    "register_entities",
    "register_events",
    "registered_entities",
    "clear",
    "query",
    "mutate",
    "query_sync",
    "mutate_sync",
    "_publish_event_sync",
]

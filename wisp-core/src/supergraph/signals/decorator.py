"""
Signal decorator for subscribing to cross-service Redis events.

Usage in a service:

    from supergraph.signals import on_event

    @on_event("accrual.completed")
    async def handle_accrual(data: dict, session: AsyncSession):
        company_id = data["company_id"]
        # Create journal entries...

Handlers receive the event data dict and an async DB session.
Each handler runs in its own transaction (commit on success, rollback on error).
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Coroutine

logger = logging.getLogger(__name__)

# Global handler registry: channel → list of async handler functions
_registry: dict[str, list[Callable[..., Coroutine]]] = {}


def on_event(channel: str):
    """
    Decorator to register an async handler for a Redis event channel.

    The handler signature must be:
        async def handler(data: dict, session: AsyncSession) -> None

    Args:
        channel: Redis pub/sub channel to subscribe to (e.g. "accrual.completed").
    """

    def decorator(fn: Callable[..., Coroutine]) -> Callable[..., Coroutine]:
        _registry.setdefault(channel, []).append(fn)
        logger.debug(f"Registered signal handler: {fn.__name__} on '{channel}'")
        return fn

    return decorator


def get_handlers(channel: str) -> list[Callable[..., Coroutine]]:
    """Get all handlers registered for a channel."""
    return _registry.get(channel, [])


def all_channels() -> list[str]:
    """Get all channels with registered handlers."""
    return list(_registry.keys())


def all_handlers() -> dict[str, list[str]]:
    """Get summary of all registered handlers (for debug/status)."""
    return {
        channel: [fn.__qualname__ for fn in handlers]
        for channel, handlers in _registry.items()
    }


def clear_registry():
    """Clear all registered handlers (useful for testing)."""
    _registry.clear()


__all__ = ["on_event", "get_handlers", "all_channels", "all_handlers", "clear_registry"]

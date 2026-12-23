"""WebSocket subscription route mounting for Supergraph monolith apps."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket

from ..api.router import get_principal


def attach_monolith_websocket(
    app: FastAPI,
    graph: dict[str, Any],
    redis_url: str,
    *,
    path: str = "/subscribe",
):
    """Mount a plain Starlette WebSocketRoute respecting FastAPI principal overrides.

    Returns the created ``WebSocketRouter`` so the monolith lifespan can call
    ``startup()`` and ``shutdown()`` deterministically.
    """
    from ..websocket import create_websocket_router

    ws_router = create_websocket_router(graph=graph, redis_url=redis_url)

    async def websocket_endpoint(websocket: WebSocket) -> None:
        principal = await _resolve_ws_principal(app, websocket)
        await ws_router.handle_connection(websocket, principal)

    app.router.routes.insert(0, WebSocketRoute(path, websocket_endpoint))
    return ws_router


async def _resolve_ws_principal(app: FastAPI, websocket: WebSocket):
    resolver = app.dependency_overrides.get(get_principal, get_principal)
    if inspect.signature(resolver).parameters:
        raw_headers = list(websocket.headers.raw)
        token = websocket.query_params.get("token")
        if token and not websocket.headers.get("authorization"):
            raw_headers.append((b"authorization", f"Bearer {token}".encode()))
        shim = SimpleNamespace(
            headers=Headers(raw=raw_headers),
            query_params=websocket.query_params,
            cookies=dict(websocket.cookies or {}),
        )
        principal = resolver(shim)
    else:
        principal = resolver()
    if inspect.isawaitable(principal):
        principal = await principal
    return principal

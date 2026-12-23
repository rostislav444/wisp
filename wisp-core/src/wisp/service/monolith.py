"""Monolith-mode in-process ASGI app registry and runtime mode toggle."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import FastAPI

_APPS: dict[str, FastAPI] = {}
_MONOLITH_ACTIVE: bool = False


def set_monolith_mode(enabled: bool = True) -> None:
    """Explicitly enable or disable in-process monolith dispatch."""
    global _MONOLITH_ACTIVE
    _MONOLITH_ACTIVE = bool(enabled)


def is_monolith() -> bool:
    """Return True when running inside a Wisp monolith process."""
    if _MONOLITH_ACTIVE:
        return True
    mode = os.getenv("WISP_MODE") or os.getenv("SUPERGRAPH_MODE") or "distributed"
    return mode.strip().lower() == "monolith"


def register_app(name: str, app: FastAPI) -> None:
    """Register an in-process ASGI sub-application under a service/domain name."""
    _APPS[name] = app


def get_app(name: str) -> FastAPI | None:
    """Retrieve a registered in-process ASGI sub-application by name."""
    return _APPS.get(name)


def service_name_from_url(service_url: str) -> str:
    """Extract logical service/domain name from ``http://<name>[:port]`` or ``<name>``."""
    if "://" in service_url:
        return urlparse(service_url).hostname or ""
    return service_url.split(":")[0].rstrip("/")


def registered_names() -> list[str]:
    """List registered in-process service/domain names."""
    return list(_APPS.keys())


def clear(*, reset_mode: bool = False) -> None:
    """Clear registered in-process ASGI sub-applications."""
    global _MONOLITH_ACTIVE
    _APPS.clear()
    if reset_mode:
        _MONOLITH_ACTIVE = False

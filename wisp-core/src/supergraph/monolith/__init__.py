"""Supergraph Monolith App Builder package."""

from __future__ import annotations

from .builder import create_monolith_app
from .compiler import compile_monolith_graph
from .domain import DomainModule, domain_from_package

__all__ = [
    "DomainModule",
    "create_monolith_app",
    "domain_from_package",
    "compile_monolith_graph",
]

"""Modular Supergraph API routes package."""

from . import authz, execution, introspection, rest, state, workflows

__all__ = [
    "authz",
    "execution",
    "introspection",
    "rest",
    "state",
    "workflows",
]

"""Backwards-compatible facade for IAM Playground endpoints."""

from __future__ import annotations

from .iam import (
    PolicyCreateModel,
    PolicyStatementModel,
    PolicyUpdateModel,
    RoleCreateModel,
    RoleUpdateModel,
    fetch_iam_data,
    get_db,
    get_iam_database_url,
    get_models,
    router,
)

__all__ = [
    "router",
    "get_db",
    "get_iam_database_url",
    "get_models",
    "fetch_iam_data",
    "PolicyStatementModel",
    "PolicyCreateModel",
    "PolicyUpdateModel",
    "RoleCreateModel",
    "RoleUpdateModel",
]

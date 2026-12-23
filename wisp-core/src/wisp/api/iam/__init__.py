"""Modular IAM Playground endpoints package."""

from __future__ import annotations

from fastapi import APIRouter

from . import policies, roles, visualization
from .db import get_db, get_iam_database_url
from .models import (
    PolicyCreateModel,
    PolicyStatementModel,
    PolicyUpdateModel,
    RoleCreateModel,
    RoleUpdateModel,
    get_models,
)
from .visualization import fetch_iam_data

router = APIRouter(prefix="/__iam", tags=["iam"])
router.include_router(visualization.router)
router.include_router(roles.router)
router.include_router(policies.router)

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

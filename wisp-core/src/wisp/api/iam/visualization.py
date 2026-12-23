"""IAM visualization endpoints (/data, /graph, /tree, /roles/graph)."""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .builders import build_binding_graph, build_iam_tree, build_roles_graph
from .db import get_db
from .models import get_full_models, get_models

logger = logging.getLogger(__name__)
router = APIRouter()


async def fetch_iam_data(
    session: AsyncSession,
    user_id: Optional[int] = None,
) -> dict[str, Any]:
    """Fetch IAM roles, policies, and role bindings from the database."""
    try:
        _, Role, _, _, RoleBinding, _ = get_full_models()
        roles_result = await session.execute(
            select(Role).options(selectinload(Role.policies))
        )
        roles = [_serialize_role(r) for r in roles_result.scalars().all()]

        bindings_query = select(RoleBinding).options(
            selectinload(RoleBinding.role),
            selectinload(RoleBinding.user),
        )
        if user_id is not None:
            bindings_query = bindings_query.where(RoleBinding.user_id == user_id)
        bindings_result = await session.execute(bindings_query)
        bindings = [_serialize_binding(b) for b in bindings_result.scalars().all()]
        return {
            "roles": roles,
            "policies": _collect_unique_policies(roles),
            "bindings": bindings,
        }
    except Exception as exc:
        logger.debug("Error fetching IAM data: %s", exc)
        return {"roles": [], "policies": [], "bindings": []}


@router.get("/data")
async def get_iam_data(
    user_id: Optional[int] = Query(None, description="Filter by user ID"),
    session: AsyncSession = Depends(get_db),
):
    """Return IAM data for visualization."""
    return {"success": True, "data": await fetch_iam_data(session, user_id)}


@router.get("/graph")
async def get_iam_graph(
    user_id: Optional[int] = Query(None, description="Filter by user ID"),
    session: AsyncSession = Depends(get_db),
):
    """Return IAM bindings as React Flow nodes and edges."""
    data = await fetch_iam_data(session, user_id=None)
    bindings = _filter_bindings(data["bindings"], user_id)
    nodes, edges = build_binding_graph(bindings, data["roles"])
    return {"success": True, "nodes": nodes, "edges": edges}


@router.get("/tree")
async def get_iam_tree(
    user_id: Optional[int] = Query(None, description="Filter by user ID"),
    session: AsyncSession = Depends(get_db),
):
    """Return IAM bindings as a hierarchical tree."""
    data = await fetch_iam_data(session, user_id=None)
    bindings = _filter_bindings(data["bindings"], user_id)
    return {"success": True, "tree": build_iam_tree(bindings, data["roles"])}


@router.get("/roles/graph")
async def get_roles_graph(session: AsyncSession = Depends(get_db)):
    """Return roles and policies as React Flow nodes and edges."""
    try:
        _, Role, _, _ = get_models()
        result = await session.execute(select(Role).options(selectinload(Role.policies)))
        nodes, edges = build_roles_graph(result.scalars().all())
        return {"success": True, "nodes": nodes, "edges": edges}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def _serialize_role(role) -> dict[str, Any]:
    return {
        "id": role.id,
        "name": role.name,
        "description": role.description,
        "policies": [
            {
                "id": p.id,
                "name": p.name,
                "effect": p.effect,
                "statements": p.statements,
            }
            for p in role.policies
        ],
    }


def _serialize_binding(binding) -> dict[str, Any]:
    return {
        "id": binding.id,
        "user_id": binding.user_id,
        "role_id": binding.role_id,
        "scope_type": binding.scope_type,
        "scope_id": binding.scope_id,
        "role": {"id": binding.role.id, "name": binding.role.name} if binding.role else None,
        "user": (
            {
                "id": binding.user.id,
                "username": binding.user.username,
                "email": binding.user.email,
            }
            if binding.user
            else None
        ),
    }


def _collect_unique_policies(roles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    policies: list[dict[str, Any]] = []
    seen: set[int] = set()
    for role in roles:
        for policy in role.get("policies", []):
            if policy["id"] not in seen:
                policies.append(policy)
                seen.add(policy["id"])
    return policies


def _filter_bindings(bindings: list[dict], user_id: Optional[int]) -> list[dict]:
    if user_id is None:
        return bindings
    return [b for b in bindings if b["user_id"] == user_id]

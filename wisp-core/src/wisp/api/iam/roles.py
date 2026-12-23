"""IAM Roles CRUD and role-policy association endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .db import get_db
from .models import RoleCreateModel, RoleUpdateModel, get_models

router = APIRouter()


@router.get("/roles")
async def list_roles(session: AsyncSession = Depends(get_db)):
    """List all roles with their attached policies."""
    try:
        _, Role, _, _ = get_models()
        result = await session.execute(select(Role).options(selectinload(Role.policies)))
        roles = [
            {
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
            for role in result.scalars().all()
        ]
        return {"success": True, "data": roles}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/roles")
async def create_role(
    role_data: RoleCreateModel,
    session: AsyncSession = Depends(get_db),
):
    """Create a new role with optional policy associations."""
    try:
        _, Role, Policy, _ = get_models()
        existing = await session.execute(select(Role).where(Role.name == role_data.name))
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail=f"Role '{role_data.name}' already exists")

        policies = []
        if role_data.policy_ids:
            res = await session.execute(select(Policy).where(Policy.id.in_(role_data.policy_ids)))
            policies = list(res.scalars().all())

        new_role = Role(
            name=role_data.name,
            description=role_data.description,
            policies=policies,
        )
        session.add(new_role)
        await session.commit()
        await session.refresh(new_role)
        return {
            "success": True,
            "data": {
                "id": new_role.id,
                "name": new_role.name,
                "description": new_role.description,
                "policy_ids": role_data.policy_ids,
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))


@router.put("/roles/{role_id}")
async def update_role(
    role_id: int,
    role_data: RoleUpdateModel,
    session: AsyncSession = Depends(get_db),
):
    """Update an existing role."""
    try:
        _, Role, Policy, _ = get_models()
        res = await session.execute(
            select(Role).where(Role.id == role_id).options(selectinload(Role.policies))
        )
        role = res.scalar_one_or_none()
        if not role:
            raise HTTPException(status_code=404, detail=f"Role {role_id} not found")

        if role_data.name is not None:
            role.name = role_data.name
        if role_data.description is not None:
            role.description = role_data.description
        if role_data.policy_ids is not None:
            pol_res = await session.execute(select(Policy).where(Policy.id.in_(role_data.policy_ids)))
            role.policies = list(pol_res.scalars().all())

        await session.commit()
        await session.refresh(role)
        return {
            "success": True,
            "data": {
                "id": role.id,
                "name": role.name,
                "description": role.description,
                "policies": [p.id for p in role.policies],
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))


@router.delete("/roles/{role_id}")
async def delete_role(role_id: int, session: AsyncSession = Depends(get_db)):
    """Delete a role."""
    try:
        _, Role, _, _ = get_models()
        res = await session.execute(select(Role).where(Role.id == role_id))
        role = res.scalar_one_or_none()
        if not role:
            raise HTTPException(status_code=404, detail=f"Role {role_id} not found")
        await session.delete(role)
        await session.commit()
        return {"success": True, "message": f"Role {role_id} deleted"}
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/roles/{role_id}/policies/{policy_id}")
async def attach_policy_to_role(
    role_id: int,
    policy_id: int,
    session: AsyncSession = Depends(get_db),
):
    """Attach a policy to a role."""
    try:
        _, Role, Policy, _ = get_models()
        role_res = await session.execute(
            select(Role).where(Role.id == role_id).options(selectinload(Role.policies))
        )
        role = role_res.scalar_one_or_none()
        if not role:
            raise HTTPException(status_code=404, detail=f"Role {role_id} not found")

        pol_res = await session.execute(select(Policy).where(Policy.id == policy_id))
        policy = pol_res.scalar_one_or_none()
        if not policy:
            raise HTTPException(status_code=404, detail=f"Policy {policy_id} not found")

        if policy in role.policies:
            return {"success": True, "message": f"Policy {policy_id} already attached to role {role_id}"}

        role.policies.append(policy)
        await session.commit()
        return {"success": True, "message": f"Policy {policy_id} attached to role {role_id}"}
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))


@router.delete("/roles/{role_id}/policies/{policy_id}")
async def detach_policy_from_role(
    role_id: int,
    policy_id: int,
    session: AsyncSession = Depends(get_db),
):
    """Detach a policy from a role."""
    try:
        _, Role, _, _ = get_models()
        role_res = await session.execute(
            select(Role).where(Role.id == role_id).options(selectinload(Role.policies))
        )
        role = role_res.scalar_one_or_none()
        if not role:
            raise HTTPException(status_code=404, detail=f"Role {role_id} not found")

        target = next((p for p in role.policies if p.id == policy_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"Policy {policy_id} not attached to role {role_id}")

        role.policies.remove(target)
        await session.commit()
        return {"success": True, "message": f"Policy {policy_id} detached from role {role_id}"}
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))

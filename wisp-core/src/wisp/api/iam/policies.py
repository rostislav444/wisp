"""IAM Policies CRUD endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_db
from .models import PolicyCreateModel, PolicyUpdateModel, get_models

router = APIRouter()


@router.get("/policies")
async def list_policies(session: AsyncSession = Depends(get_db)):
    """List all policies."""
    try:
        _, _, Policy, _ = get_models()
        result = await session.execute(select(Policy))
        policies = [
            {
                "id": p.id,
                "name": p.name,
                "effect": p.effect,
                "statements": p.statements,
            }
            for p in result.scalars().all()
        ]
        return {"success": True, "data": policies}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/policies")
async def create_policy(
    policy_data: PolicyCreateModel,
    session: AsyncSession = Depends(get_db),
):
    """Create a new policy."""
    try:
        _, _, Policy, _ = get_models()
        existing = await session.execute(select(Policy).where(Policy.name == policy_data.name))
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail=f"Policy '{policy_data.name}' already exists")

        statements = [stmt.model_dump() for stmt in policy_data.statements]
        new_policy = Policy(
            name=policy_data.name,
            effect=policy_data.effect,
            statements=statements,
        )
        session.add(new_policy)
        await session.commit()
        await session.refresh(new_policy)
        return {
            "success": True,
            "data": {
                "id": new_policy.id,
                "name": new_policy.name,
                "effect": new_policy.effect,
                "statements": new_policy.statements,
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))


@router.put("/policies/{policy_id}")
async def update_policy(
    policy_id: int,
    policy_data: PolicyUpdateModel,
    session: AsyncSession = Depends(get_db),
):
    """Update an existing policy."""
    try:
        _, _, Policy, _ = get_models()
        res = await session.execute(select(Policy).where(Policy.id == policy_id))
        policy = res.scalar_one_or_none()
        if not policy:
            raise HTTPException(status_code=404, detail=f"Policy {policy_id} not found")

        if policy_data.name is not None:
            policy.name = policy_data.name
        if policy_data.effect is not None:
            policy.effect = policy_data.effect
        if policy_data.statements is not None:
            policy.statements = [stmt.model_dump() for stmt in policy_data.statements]

        await session.commit()
        await session.refresh(policy)
        return {
            "success": True,
            "data": {
                "id": policy.id,
                "name": policy.name,
                "effect": policy.effect,
                "statements": policy.statements,
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))


@router.delete("/policies/{policy_id}")
async def delete_policy(policy_id: int, session: AsyncSession = Depends(get_db)):
    """Delete a policy."""
    try:
        _, _, Policy, _ = get_models()
        res = await session.execute(select(Policy).where(Policy.id == policy_id))
        policy = res.scalar_one_or_none()
        if not policy:
            raise HTTPException(status_code=404, detail=f"Policy {policy_id} not found")
        await session.delete(policy)
        await session.commit()
        return {"success": True, "message": f"Policy {policy_id} deleted"}
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=500, detail=str(exc))

"""Pydantic schemas and SQLAlchemy models for IAM Playground endpoints."""

from __future__ import annotations

import enum
from typing import Optional

from pydantic import BaseModel
from sqlalchemy import JSON, Column, ForeignKey, Integer, String, Table
from sqlalchemy.orm import declarative_base, relationship


class PolicyStatementModel(BaseModel):
    """Policy statement schema."""

    actions: list[str]
    resources: list[str]
    conditions: dict = {}


class PolicyCreateModel(BaseModel):
    """Policy creation payload."""

    name: str
    effect: str
    statements: list[PolicyStatementModel]


class PolicyUpdateModel(BaseModel):
    """Policy update payload."""

    name: Optional[str] = None
    effect: Optional[str] = None
    statements: Optional[list[PolicyStatementModel]] = None


class RoleCreateModel(BaseModel):
    """Role creation payload."""

    name: str
    description: str = ""
    policy_ids: list[int] = []


class RoleUpdateModel(BaseModel):
    """Role update payload."""

    name: Optional[str] = None
    description: Optional[str] = None
    policy_ids: Optional[list[int]] = None


_CACHED_MODELS = None


def _build_models():
    base = declarative_base()

    class PolicyEffect(str, enum.Enum):
        ALLOW = "allow"
        DENY = "deny"

    role_policies = Table(
        "iam_role_policies",
        base.metadata,
        Column("role_id", Integer, ForeignKey("iam_roles.id"), primary_key=True),
        Column("policy_id", Integer, ForeignKey("iam_policies.id"), primary_key=True),
    )

    class Role(base):
        __tablename__ = "iam_roles"
        id = Column(Integer, primary_key=True)
        name = Column(String)
        description = Column(String)
        policies = relationship("Policy", secondary=role_policies, lazy="selectin")

    class Policy(base):
        __tablename__ = "iam_policies"
        id = Column(Integer, primary_key=True)
        name = Column(String)
        effect = Column(String)
        statements = Column(JSON)

    class User(base):
        __tablename__ = "users"
        id = Column(Integer, primary_key=True)
        username = Column(String)
        email = Column(String)

    class RoleBinding(base):
        __tablename__ = "iam_role_bindings"
        id = Column(Integer, primary_key=True)
        user_id = Column(Integer, ForeignKey("users.id"))
        role_id = Column(Integer, ForeignKey("iam_roles.id"))
        scope_type = Column(String, nullable=True)
        scope_id = Column(Integer, nullable=True)
        role = relationship("Role", lazy="selectin")
        user = relationship("User", lazy="selectin")

    return base, Role, Policy, role_policies, RoleBinding, User


def get_models():
    """Return cached (Base, Role, Policy, role_policies) tuple."""
    global _CACHED_MODELS
    if _CACHED_MODELS is None:
        _CACHED_MODELS = _build_models()
    base, role, policy, role_policies, _, _ = _CACHED_MODELS
    return base, role, policy, role_policies


def get_full_models():
    """Return cached (Base, Role, Policy, role_policies, RoleBinding, User)."""
    global _CACHED_MODELS
    if _CACHED_MODELS is None:
        _CACHED_MODELS = _build_models()
    return _CACHED_MODELS

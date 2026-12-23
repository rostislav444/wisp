"""Mutation authorization gate and tenant stamping."""

from __future__ import annotations

import logging

from ...core.errors import IAMError
from ...iam.service import (
    _OP_TO_ACTION,
    _SHIELD_MESSAGES,
    evaluate_mutation_shield,
    iam_service,
)
from ...runtime.context import Principal

logger = logging.getLogger(__name__)

_WRITE_OPS = ("create", "get_or_create", "update", "rewrite", "delete")


async def _authorize_mutation(mutation, graph: dict, principal: Principal) -> None:
    """Authorize a write mutation and inject tenant guards/data in place."""
    decision = iam_service.check_mutation_access(principal, mutation, graph)
    if decision.would_deny:
        logger.warning(
            "[RBAC] would-deny %s %s (mode=%s, principal=%s): %s",
            getattr(mutation, "operation", "?"),
            getattr(mutation, "entity", "?"),
            decision.mode,
            getattr(principal, "id", None),
            decision.reason,
        )

    op = getattr(mutation, "operation", "")
    if op in _WRITE_OPS:
        _enforce_mutation_shield(mutation, op, graph, principal)

    if not decision.allow:
        _raise_decision_denied(mutation, op, decision, principal)

    if decision.guard_filters:
        mutation.filters = {
            **(getattr(mutation, "filters", None) or {}),
            **decision.guard_filters,
        }
    if decision.inject_data:
        mutation.data = {
            **(getattr(mutation, "data", None) or {}),
            **decision.inject_data,
        }

    if op in ("create", "get_or_create"):
        _stamp_tenant_id(mutation, graph, principal)


def _enforce_mutation_shield(mutation, op: str, graph: dict, principal: Principal) -> None:
    entity_name = getattr(mutation, "entity", "")
    shield = evaluate_mutation_shield(
        principal, entity_name, _OP_TO_ACTION.get(op, "write"), graph
    )
    if not shield.allow:
        logger.warning(
            "[RBAC-shield] DENY user=%s roles=%s op=%s entity=%s module=%s "
            "company=%s code=%s reason=%s",
            getattr(principal, "id", None),
            getattr(principal, "roles", None),
            op,
            entity_name,
            shield.module,
            (getattr(mutation, "data", None) or {}).get("company_id")
            or (principal.extra or {}).get("company_ids"),
            shield.code,
            shield.reason,
        )
        raise IAMError(shield.message, code=shield.code)


def _raise_decision_denied(mutation, op: str, decision, principal: Principal) -> None:
    code = decision.reason.split(":", 1)[0]
    logger.warning(
        "[RBAC-shield] DENY user=%s roles=%s op=%s entity=%s "
        "company=%s code=%s reason=%s",
        getattr(principal, "id", None),
        getattr(principal, "roles", None),
        op,
        getattr(mutation, "entity", "?"),
        (getattr(mutation, "data", None) or {}).get("company_id")
        or (principal.extra or {}).get("company_ids"),
        code,
        decision.reason,
    )
    raise IAMError(
        _SHIELD_MESSAGES.get(code, f"Access denied: {decision.reason}"),
        code=code if code in _SHIELD_MESSAGES else "rbac_forbidden",
    )


def _stamp_tenant_id(mutation, graph: dict, principal: Principal) -> None:
    entity_def = graph.get("entities", {}).get(getattr(mutation, "entity", None), {}) or {}
    fields = entity_def.get("fields", {}) or {}
    if "tenant_id" not in fields:
        return
    data = getattr(mutation, "data", None) or {}
    tid = (principal.extra or {}).get("tenant_id")
    if tid and not data.get("tenant_id"):
        mutation.data = {**data, "tenant_id": tid}

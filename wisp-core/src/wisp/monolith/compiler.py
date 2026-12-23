"""In-process graph compilation for Supergraph monolith applications."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from ..core.fk_resolution import FkResolution, resolve_fk_targets
from ..core.hcl import transform_graph_to_new_format
from ..service.schema import get_service_schema
from ..viewsets import ModelViewSet
from ..workflows import Workflow
from .domain import DomainModule

logger = logging.getLogger(__name__)


def compile_monolith_graph(
    domains: Sequence[DomainModule],
    workflows_by_domain: dict[str, dict[str, Workflow]],
) -> tuple[dict[str, Any], FkResolution]:
    """Compile a unified GraphJSON directly in memory from ``DomainModule``s.

    Performs the same merge, attached-relations binding, deterministic FK
    resolution, and HCL/GraphJSON normalization as ``Gateway``, without making
    a single network or HTTP ``/__schema`` call.
    """
    entities: dict[str, Any] = {}
    websockets: dict[str, Any] = {}
    attached_relations: list[dict[str, Any]] = []
    workflow_schemas: dict[str, dict[str, Any]] = {}
    services: dict[str, dict[str, str]] = {}

    for domain in domains:
        services[domain.name] = {"url": f"http://{domain.name}"}
        domain_wfs = workflows_by_domain.get(domain.name, {})
        schema = get_service_schema(
            list(domain.viewsets),
            workflows=domain_wfs.values() if domain_wfs else None,
        )
        _bind_default_service_name(domain, schema)

        for entity_name, entity_def in schema.get("entities", {}).items():
            if entity_name in entities:
                raise ValueError(
                    f"Duplicate entity '{entity_name}' registered by domain '{domain.name}' "
                    f"(already owned by '{entities[entity_name].get('service')}')"
                )
            entities[entity_name] = entity_def

        for ws_name, ws_def in schema.get("websockets", {}).items():
            websockets[ws_name] = ws_def

        attached_relations.extend(schema.get("attached_relations", []))

        if isinstance(schema.get("workflows"), dict):
            workflow_schemas[domain.name] = schema["workflows"]

    _apply_attached_relations(entities, attached_relations)
    fk_report = resolve_fk_targets(entities)
    for unresolved in fk_report.unresolved:
        logger.debug("Unresolved FK in monolith graph: %s", unresolved)

    legacy_graph = {
        "version": 1,
        "services": services,
        "entities": entities,
    }
    graph = transform_graph_to_new_format(legacy_graph)
    if websockets:
        graph["websockets"] = websockets
    if workflow_schemas:
        graph["workflow_schemas"] = workflow_schemas
    return graph, fk_report


def _bind_default_service_name(domain: DomainModule, schema: dict[str, Any]) -> None:
    """Bind entities whose ViewSet omitted ``service`` to ``domain.name``."""
    explicit_services: dict[str, str] = {}
    for vs in domain.viewsets:
        if isinstance(vs, type) and issubclass(vs, ModelViewSet):
            if getattr(vs, "service", None):
                explicit_services[vs.get_entity_name()] = vs.service

    for entity_name, entity_def in schema.get("entities", {}).items():
        if entity_name not in explicit_services:
            entity_def["service"] = domain.name


def _apply_attached_relations(
    entities: dict[str, Any],
    attached_relations: list[dict[str, Any]],
) -> None:
    for attach in attached_relations:
        parent_entity = attach.get("parent_entity")
        if parent_entity not in entities:
            continue
        parent = entities[parent_entity]
        parent.setdefault("relations", {})
        rel_def: dict[str, Any] = {
            "target": attach["target_entity"],
            "cardinality": attach.get("cardinality", "many"),
        }
        for key in ("kind", "provider", "type", "status", "direction", "through", "ref"):
            if attach.get(key):
                rel_def[key] = attach[key]
        parent["relations"][attach["name"]] = rel_def

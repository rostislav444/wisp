"""Graph schema introspection endpoints (JSON, HCL, TypeScript, entity form metadata)."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException
from fastapi.responses import PlainTextResponse

from ...core.hcl import to_hcl
from ...core.typescript_generator import generate_typescript
from .state import get_graph, router

_FORM_TYPE_MAP = {
    "int": "integer",
    "int?": "integer",
    "bigint": "integer",
    "bigint?": "integer",
    "string": "string",
    "string?": "string",
    "text": "textarea",
    "text?": "textarea",
    "bool": "boolean",
    "bool?": "boolean",
    "datetime": "date",
    "datetime?": "date",
    "date": "date",
    "date?": "date",
    "float": "float",
    "float?": "float",
    "decimal": "float",
    "decimal?": "float",
    "json": "string",
    "json?": "string",
}


@router.get("/__graph")
async def get_graph_endpoint(graph: dict = Depends(get_graph)) -> dict:
    """Return the compiled graph schema (JSON)."""
    return graph


@router.get("/__graph.hcl", response_class=PlainTextResponse)
async def get_graph_hcl(graph: dict = Depends(get_graph)) -> str:
    """Return the compiled graph schema in HCL format."""
    return to_hcl(graph)


@router.get("/__graph/workflows")
async def get_workflows_schema(graph: dict = Depends(get_graph)) -> dict[str, Any]:
    """Return aggregated workflow schemas from all services."""
    return {"workflows": graph.get("workflow_schemas", {})}


@router.get("/__graph.ts", response_class=PlainTextResponse)
async def get_graph_typescript(graph: dict = Depends(get_graph)) -> str:
    """Return TypeScript types generated from the compiled graph schema."""
    return generate_typescript(graph)


@router.get("/__graph/entity/{entity}")
async def get_entity_schema(
    entity: str,
    graph: dict = Depends(get_graph),
) -> dict[str, Any]:
    """Return schema and form metadata for a single entity.

    FK metadata comes exclusively from declared relations or
    ``resolve_fk_targets()`` (``field_def["fk"]["target_entity"]``), never
    from name-based guessing.
    """
    entities = graph.get("entities", {})
    if entity not in entities:
        raise HTTPException(
            status_code=404,
            detail={"error": f"Entity '{entity}' not found"},
        )

    entity_def = entities[entity]
    fields = entity_def.get("fields", {})
    relations = entity_def.get("relations", {})
    fk_to_rel = _index_fk_relations(relations)
    processed_fields = {
        name: _build_field_info(name, fdef, fk_to_rel)
        for name, fdef in fields.items()
    }
    processed_relations, selectable = _build_relations_meta(relations)
    return {
        "name": entity,
        "keys": entity_def.get("keys", ["id"]),
        "fields": processed_fields,
        "relations": processed_relations,
        "selectableRelations": selectable,
    }


def _detect_form_type(field_name: str, field_type: str) -> str:
    base_type = _FORM_TYPE_MAP.get(field_type, "string")
    if base_type == "string":
        lowered = field_name.lower()
        if "email" in lowered:
            return "email"
        if "phone" in lowered:
            return "phone"
    return base_type


def _index_fk_relations(relations: dict[str, Any]) -> dict[str, tuple[str, dict]]:
    fk_map: dict[str, tuple[str, dict]] = {}
    for rel_name, rel_def in relations.items():
        ref = rel_def.get("ref", {})
        if ref and rel_def.get("cardinality") == "one":
            from_field = ref.get("from_field")
            if from_field:
                fk_map[from_field] = (rel_name, rel_def)
    return fk_map


def _build_field_info(
    field_name: str,
    field_def: dict[str, Any],
    fk_to_rel: dict[str, tuple[str, dict]],
) -> dict[str, Any]:
    field_type = field_def.get("type", "string")
    is_nullable = field_type.endswith("?") or field_def.get("nullable", True)
    field_info: dict[str, Any] = {
        "name": field_name,
        "type": field_type.rstrip("?"),
        "required": not is_nullable,
        "formType": _detect_form_type(field_name, field_type),
        "sortable": field_def.get("sortable", False),
        "filters": field_def.get("filters", []),
    }
    _attach_fk_metadata(field_name, field_def, fk_to_rel, field_info)
    return field_info


def _attach_fk_metadata(
    field_name: str,
    field_def: dict[str, Any],
    fk_to_rel: dict[str, tuple[str, dict]],
    field_info: dict[str, Any],
) -> None:
    if field_name in fk_to_rel:
        rel_name, rel_def = fk_to_rel[field_name]
        field_info["formType"] = "select"
        field_info["foreignKey"] = {
            "entity": rel_def.get("target"),
            "relationName": rel_name,
            "labelField": "name",
        }
        return

    fk_meta = field_def.get("fk") or {}
    target_entity = fk_meta.get("target_entity")
    if target_entity:
        field_info["formType"] = "select"
        field_info["foreignKey"] = {
            "entity": target_entity,
            "relationName": field_name[:-3] if field_name.endswith("_id") else field_name,
            "labelField": "name",
        }
    elif fk_meta.get("target_table"):
        field_info["unresolvedForeignKey"] = {
            "targetTable": fk_meta.get("target_table"),
            "candidates": fk_meta.get("target_candidates", []),
        }


def _build_relations_meta(
    relations: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    processed: dict[str, Any] = {}
    selectable: list[str] = []
    for rel_name, rel_def in relations.items():
        cardinality = rel_def.get("cardinality", "many")
        ref = rel_def.get("ref", {})
        processed[rel_name] = {
            "target": rel_def.get("target"),
            "cardinality": cardinality,
            "refField": ref.get("from_field") if ref else None,
        }
        if cardinality == "one" and ref:
            selectable.append(rel_name)
    return processed, selectable

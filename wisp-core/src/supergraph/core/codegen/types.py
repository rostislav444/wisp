"""Entity TypeScript interface, filter, input, and query config generators."""

from __future__ import annotations

_SCALAR_TYPE_MAP = {
    "string": "string",
    "text": "string",
    "uuid": "string",
    "int": "number",
    "bigint": "number",
    "float": "number",
    "decimal": "number",
    "bool": "boolean",
    "datetime": "string",
    "date": "string",
    "json": "Record<string, unknown>",
}

_FILTER_TYPE_MAP = {
    "string": "StringFilter",
    "text": "StringFilter",
    "uuid": "StringFilter",
    "int": "NumberFilter",
    "bigint": "NumberFilter",
    "float": "NumberFilter",
    "decimal": "NumberFilter",
    "bool": "BooleanFilter",
    "datetime": "DateFilter",
    "date": "DateFilter",
    "json": "JsonFilter",
}


def map_field_type(field: dict) -> str:
    """Map a compiled schema field definition to its TypeScript type."""
    raw_type = str(field.get("type", "string")).rstrip("?")
    nullable = bool(field.get("nullable", False)) or str(field.get("type", "")).endswith("?")

    if raw_type == "enum":
        enum_values = field.get("enum_values") or []
        base_type = " | ".join(f"'{v}'" for v in enum_values) if enum_values else "string"
    else:
        base_type = _SCALAR_TYPE_MAP.get(raw_type, "unknown")

    return f"{base_type} | null" if nullable else base_type


def get_filter_type(field: dict) -> str:
    """Map a compiled schema field definition to its filter type."""
    raw_type = str(field.get("type", "string")).rstrip("?")
    if raw_type == "enum":
        enum_values = field.get("enum_values") or []
        if enum_values:
            enum_union = " | ".join(f"'{v}'" for v in enum_values)
            return f"EnumFilter<{enum_union}>"
        return "StringFilter"
    return _FILTER_TYPE_MAP.get(raw_type, "StringFilter")


def generate_entity_interface(entity_name: str, entity: dict) -> list[str]:
    """Generate the TypeScript interface for an entity."""
    lines = [f"export interface {entity_name} {{"]
    fields = sorted(
        (entity.get("fields") or {}).items(),
        key=lambda item: (0 if item[0] == "id" else (1 if item[0].endswith("_id") else 2), item[0]),
    )
    for field_name, field in fields:
        ts_type = map_field_type(field)
        optional = "?" if field.get("nullable") else ""
        lines.append(f"  {field_name}{optional}: {ts_type}")

    relations = entity.get("relations") or {}
    if relations:
        lines.append("  // Relations")
        for rel_name, rel in sorted(relations.items()):
            target = rel.get("target") or "unknown"
            if rel.get("cardinality") == "many":
                lines.append(f"  {rel_name}?: {target}[]")
            else:
                lines.append(f"  {rel_name}?: {target} | null")

    lines.append("}")
    return lines


def generate_fields_type(entity_name: str, entity: dict) -> str:
    """Generate a string-literal union of all field names for an entity."""
    field_names = sorted((entity.get("fields") or {}).keys())
    if not field_names:
        return f"export type {entity_name}Fields = never"
    return f"export type {entity_name}Fields = {' | '.join(repr(f) for f in field_names)}"


def generate_filters_type(entity_name: str, entity: dict) -> list[str]:
    """Generate the filter object type for an entity (supports operator keys)."""
    lines = [f"export interface {entity_name}Filters {{"]
    for field_name, field in sorted((entity.get("fields") or {}).items()):
        lines.append(f"  {field_name}?: {get_filter_type(field)}")
    lines.append("  [operatorKey: string]: unknown")
    lines.append("}")
    return lines


def generate_relations_type(entity_name: str, entity: dict) -> list[str]:
    """Generate nested relation selection config type."""
    relations = entity.get("relations") or {}
    if not relations:
        return [f"export type {entity_name}Relations = Record<string, never>"]
    lines = [f"export interface {entity_name}Relations {{"]
    for rel_name, rel in sorted(relations.items()):
        target = rel.get("target") or "Record<string, unknown>"
        target_cfg = f"{target}QueryConfig" if rel.get("target") else "Record<string, unknown>"
        lines.append(f"  {rel_name}?: {target_cfg} | true | string[]")
    lines.append("}")
    return lines


def generate_create_input_type(entity_name: str, entity: dict) -> list[str]:
    """Generate the create mutation payload type."""
    lines = [f"export interface {entity_name}CreateInput {{"]
    for field_name, field in sorted((entity.get("fields") or {}).items()):
        if field_name == "id":
            continue
        ts_type = map_field_type(field)
        optional = "?" if field.get("nullable") else ""
        lines.append(f"  {field_name}{optional}: {ts_type}")
    lines.append("}")
    return lines


def generate_update_input_type(entity_name: str, entity: dict) -> list[str]:
    """Generate the partial update mutation payload type."""
    lines = [f"export interface {entity_name}UpdateInput {{", "  id: number"]
    for field_name, field in sorted((entity.get("fields") or {}).items()):
        if field_name == "id":
            continue
        lines.append(f"  {field_name}?: {map_field_type(field)}")
    lines.append("}")
    return lines


def generate_query_config_type(entity_name: str, entity: dict) -> list[str]:
    """Generate the query configuration interface for an entity."""
    return [
        f"export interface {entity_name}QueryConfig {{",
        f"  fields?: {entity_name}Fields[]",
        f"  filters?: {entity_name}Filters",
        f"  relations?: {entity_name}Relations",
        "  expand?: Record<string, string[] | { fields: string[]; include_inactive?: boolean }>",
        "  aggregate?: Array<{ fn: 'count' | 'sum' | 'avg' | 'min' | 'max'; field?: string; as?: string }>",
        f"  group_by?: {entity_name}Fields[]",
        f"  order?: OrderingConfig<{entity_name}Fields>[]",
        f"  ordering?: OrderingConfig<{entity_name}Fields>[]",
        "  limit?: number",
        "  offset?: number",
        "  include_inactive?: boolean",
        "}",
    ]

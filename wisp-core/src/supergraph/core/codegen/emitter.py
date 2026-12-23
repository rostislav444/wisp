"""Full TypeScript module emitter compatible with @supergraph/use-supergraph."""

from __future__ import annotations

from datetime import datetime, timezone

from .types import (
    generate_create_input_type,
    generate_entity_interface,
    generate_fields_type,
    generate_filters_type,
    generate_query_config_type,
    generate_relations_type,
    generate_update_input_type,
)
from .workflows import generate_workflow_sections


def generate_typescript(
    graph: dict,
    *,
    include_react_hooks: bool = True,
    import_from: str = "@supergraph/use-supergraph",
) -> str:
    """Generate strict TypeScript types, client helpers, React hooks, and actions.

    Output compiles directly against ``wisp-frontend``
    (``@supergraph/use-supergraph`` and ``@supergraph/use-supergraph/react``)
    with zero external dependencies.
    """
    entities = sorted((graph.get("entities") or {}).items())
    workflow_schemas = graph.get("workflow_schemas") or {}
    has_workflows = any(bool(v) for v in workflow_schemas.values() if isinstance(v, dict))

    lines = _emit_header(import_from, include_react_hooks, has_workflows)
    lines.extend(_emit_entity_names(entities))

    for entity_name, entity in entities:
        lines.extend(_emit_entity_block(entity_name, entity, include_react_hooks))

    lines.extend(_emit_clients_aggregate(entities))
    if include_react_hooks:
        lines.extend(_emit_hooks_aggregate(entities))
    if has_workflows:
        lines.extend(generate_workflow_sections(workflow_schemas))
    lines.extend(_emit_entity_type_map(entities))
    return "\n".join(lines)


def _emit_header(
    import_from: str,
    include_react_hooks: bool,
    has_workflows: bool,
) -> list[str]:
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    runtime_imports = ["query", "queryPaginated", "queryOne", "mutate"]
    if has_workflows:
        runtime_imports.extend(["runAction", "enqueueAction", "fetchActionJob"])

    type_imports = [
        "StringFilter",
        "NumberFilter",
        "BooleanFilter",
        "DateFilter",
        "EnumFilter",
        "JsonFilter",
        "OrderingConfig",
        "PaginatedResult",
    ]
    if has_workflows:
        type_imports.append("WorkflowJobRow")

    lines = [
        "// Auto-generated TypeScript types and client helpers from Supergraph schema",
        "// Do not edit manually - regenerate with: supergraph codegen",
        f"// Generated at: {timestamp}",
        "",
        f"import {{ {', '.join(runtime_imports)} }} from '{import_from}'",
        "import type {",
        *[f"  {t}," for t in type_imports],
        f"}} from '{import_from}'",
    ]
    if include_react_hooks:
        react_pkg = f"{import_from}/react"
        lines.extend([
            f"import {{ useQuery }} from '{react_pkg}'",
            f"import type {{ UseQueryOptions, UseQueryResult }} from '{react_pkg}'",
        ])
    lines.append("")
    return lines


def _emit_entity_names(entities: list[tuple[str, dict]]) -> list[str]:
    union = " | ".join(repr(name) for name, _ in entities) if entities else "never"
    return [
        "// " + "=" * 76,
        "// Entity Names",
        "// " + "=" * 76,
        "",
        f"export type EntityName = {union}",
        "",
    ]


def _emit_entity_block(
    entity_name: str,
    entity: dict,
    include_react_hooks: bool,
) -> list[str]:
    lines: list[str] = [
        "// " + "=" * 76,
        f"// {entity_name}",
        "// " + "=" * 76,
        "",
    ]
    lines.extend(generate_entity_interface(entity_name, entity))
    lines.append("")
    lines.append(generate_fields_type(entity_name, entity))
    lines.append("")
    lines.extend(generate_filters_type(entity_name, entity))
    lines.append("")
    lines.extend(generate_relations_type(entity_name, entity))
    lines.append("")
    lines.extend(generate_create_input_type(entity_name, entity))
    lines.append("")
    lines.extend(generate_update_input_type(entity_name, entity))
    lines.append("")
    lines.extend(generate_query_config_type(entity_name, entity))
    lines.append("")
    lines.extend(_emit_entity_client(entity_name))
    lines.append("")
    if include_react_hooks:
        lines.extend(_emit_entity_hooks(entity_name))
        lines.append("")
    return lines


def _emit_entity_client(entity_name: str) -> list[str]:
    return [
        f"export const {entity_name}Client = {{",
        f"  list(config: {entity_name}QueryConfig = {{}}): Promise<{entity_name}[]> {{",
        f"    return query<{entity_name}[]>({{ {entity_name}: config }})",
        "  },",
        f"  paginated(config: {entity_name}QueryConfig = {{}}): Promise<PaginatedResult<{entity_name}>> {{",
        f"    return queryPaginated<{entity_name}>({{ {entity_name}: config }})",
        "  },",
        f"  one(id: number, config?: Omit<{entity_name}QueryConfig, 'filters' | 'limit'>): Promise<{entity_name} | null> {{",
        f"    return queryOne<{entity_name}>('{entity_name}', id, config as Record<string, unknown>)",
        "  },",
        f"  create(data: {entity_name}CreateInput): Promise<{entity_name}> {{",
        f"    return mutate<{entity_name}>('create', '{entity_name}', data)",
        "  },",
        f"  update(data: {entity_name}UpdateInput): Promise<{entity_name}> {{",
        f"    return mutate<{entity_name}>('update', '{entity_name}', data)",
        "  },",
        "  remove(id: number): Promise<unknown> {",
        f"    return mutate('delete', '{entity_name}', {{ id }})",
        "  },",
        "}",
    ]


def _emit_entity_hooks(entity_name: str) -> list[str]:
    return [
        f"export const {entity_name}Hooks = {{",
        f"  useMany(config: {entity_name}QueryConfig = {{}}, options?: UseQueryOptions<{entity_name}[]>): UseQueryResult<{entity_name}[]> {{",
        "    const key = JSON.stringify(config)",
        f"    return useQuery(() => {entity_name}Client.list(config), [key], options)",
        "  },",
        f"  usePaginated(config: {entity_name}QueryConfig = {{}}, options?: UseQueryOptions<PaginatedResult<{entity_name}>>): UseQueryResult<PaginatedResult<{entity_name}>> {{",
        "    const key = JSON.stringify(config)",
        f"    return useQuery(() => {entity_name}Client.paginated(config), [key], options)",
        "  },",
        f"  useOne(id: number | null | undefined, config?: Omit<{entity_name}QueryConfig, 'filters' | 'limit'>, options?: UseQueryOptions<{entity_name} | null>): UseQueryResult<{entity_name} | null> {{",
        "    const key = JSON.stringify(config ?? null)",
        f"    return useQuery(() => (id == null ? Promise.resolve(null) : {entity_name}Client.one(id, config)), [id, key], {{ ...options, enabled: (options?.enabled ?? true) && id != null }})",
        "  },",
        "}",
    ]


def _emit_clients_aggregate(entities: list[tuple[str, dict]]) -> list[str]:
    return [
        "// " + "=" * 76,
        "// Combined Client & Hooks Exports",
        "// " + "=" * 76,
        "",
        "export const entities = {",
        *[f"  {name}: {name}Client," for name, _ in entities],
        "}",
        "",
    ]


def _emit_hooks_aggregate(entities: list[tuple[str, dict]]) -> list[str]:
    return [
        "export const hooks = {",
        *[f"  {name}: {name}Hooks," for name, _ in entities],
        "}",
        "",
    ]


def _emit_entity_type_map(entities: list[tuple[str, dict]]) -> list[str]:
    return [
        "export type EntityTypeMap = {",
        *[f"  {name}: {name}" for name, _ in entities],
        "}",
        "",
    ]

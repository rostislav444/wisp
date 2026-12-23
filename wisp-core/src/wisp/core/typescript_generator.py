"""Backwards-compatible facade for TypeScript code generation."""

from __future__ import annotations

from .codegen import (
    generate_create_input_type,
    generate_entity_interface,
    generate_fields_type,
    generate_filters_type,
    generate_query_config_type,
    generate_relations_type,
    generate_typescript,
    generate_update_input_type,
    generate_workflow_sections,
    get_filter_type,
    map_field_type,
)

__all__ = [
    "generate_typescript",
    "generate_workflow_sections",
    "map_field_type",
    "get_filter_type",
    "generate_entity_interface",
    "generate_fields_type",
    "generate_filters_type",
    "generate_relations_type",
    "generate_create_input_type",
    "generate_update_input_type",
    "generate_query_config_type",
]

"""Workflow action TypeScript type and wrapper generators."""

from __future__ import annotations

import re
from typing import Any


def generate_workflow_sections(workflow_schemas: dict[str, dict[str, Any]]) -> list[str]:
    """Emit typed Input/Output types and ``actions`` wrappers for all workflows."""
    if not workflow_schemas:
        return []

    lines: list[str] = [
        "// " + "=" * 76,
        "// Typed Workflow Actions",
        "// " + "=" * 76,
        "",
    ]

    service_entries: list[tuple[str, list[tuple[str, str, str, str]]]] = []

    for service_name in sorted(workflow_schemas.keys()):
        wfs = workflow_schemas.get(service_name) or {}
        if not isinstance(wfs, dict) or not wfs:
            continue
        wf_items: list[tuple[str, str, str, str]] = []
        for wf_name in sorted(wfs.keys()):
            wf_def = wfs[wf_name] or {}
            prefix = _to_pascal(f"{service_name}_{wf_name}")
            in_type = f"{prefix}Input"
            out_type = f"{prefix}Output"
            in_schema = wf_def.get("input_schema")
            out_schema = wf_def.get("output_schema")

            lines.extend(_schema_to_ts_type(in_type, in_schema))
            lines.append("")
            lines.extend(_schema_to_ts_type(out_type, out_schema))
            lines.append("")
            wf_items.append((wf_name, _to_camel(wf_name), in_type, out_type))
        if wf_items:
            service_entries.append((service_name, wf_items))

    if not service_entries:
        return []

    lines.append("export const actions = {")
    for service_name, wf_items in service_entries:
        svc_key = _ts_prop_key(service_name)
        lines.append(f"  {svc_key}: {{")
        for wf_name, method_key, in_type, out_type in wf_items:
            lines.extend([
                f"    {method_key}: {{",
                f"      run(input: {in_type}): Promise<{out_type}> {{",
                f"        return runAction<{out_type}>({service_name!r}, {wf_name!r}, input as unknown as Record<string, unknown>)",
                "      },",
                f"      enqueue(input: {in_type}, options?: {{ initiatedBy?: string }}): Promise<WorkflowJobRow<{out_type}>> {{",
                f"        return enqueueAction<{out_type}>({service_name!r}, {wf_name!r}, input as unknown as Record<string, unknown>, options)",
                "      },",
                f"      fetchJob(jobId: number): Promise<WorkflowJobRow<{out_type}>> {{",
                f"        return fetchActionJob<{out_type}>({service_name!r}, jobId)",
                "      },",
                "    },",
            ])
        lines.append("  },")
    lines.extend(["} as const", ""])
    return lines


def _schema_to_ts_type(type_name: str, schema: dict[str, Any] | None) -> list[str]:
    if not isinstance(schema, dict) or not schema.get("properties"):
        return [f"export type {type_name} = Record<string, unknown>"]
    defs = schema.get("$defs") or schema.get("definitions") or {}
    required = set(schema.get("required") or [])
    lines = [f"export interface {type_name} {{"]
    for prop_name, prop_schema in sorted(schema["properties"].items()):
        opt = "" if prop_name in required else "?"
        ts_type = _json_schema_to_ts(prop_schema, defs)
        lines.append(f"  {prop_name}{opt}: {ts_type}")
    lines.append("}")
    return lines


def _json_schema_to_ts(schema: Any, defs: dict[str, Any]) -> str:
    if not isinstance(schema, dict):
        return "unknown"
    if "$ref" in schema:
        ref_name = schema["$ref"].rsplit("/", 1)[-1]
        if ref_name in defs:
            return _json_schema_to_ts(defs[ref_name], defs)
        return "Record<string, unknown>"
    if "anyOf" in schema:
        parts = [_json_schema_to_ts(opt, defs) for opt in schema["anyOf"]]
        return " | ".join(dict.fromkeys(parts))
    if "enum" in schema and isinstance(schema["enum"], list):
        return " | ".join(_ts_literal(v) for v in schema["enum"])

    js_type = schema.get("type")
    if js_type == "string":
        return "string"
    if js_type in ("integer", "number"):
        return "number"
    if js_type == "boolean":
        return "boolean"
    if js_type == "null":
        return "null"
    if js_type == "array":
        item_ts = _json_schema_to_ts(schema.get("items"), defs)
        return f"Array<{item_ts}>"
    if js_type == "object":
        props = schema.get("properties")
        if isinstance(props, dict) and props:
            req = set(schema.get("required") or [])
            fields = ", ".join(
                f"{k}{'' if k in req else '?'}: {_json_schema_to_ts(v, defs)}"
                for k, v in sorted(props.items())
            )
            return f"{{ {fields} }}"
        return "Record<string, unknown>"
    return "unknown"


def _ts_literal(val: Any) -> str:
    if isinstance(val, str):
        return repr(val)
    if isinstance(val, bool):
        return "true" if val else "false"
    if val is None:
        return "null"
    return str(val)


def _to_pascal(raw: str) -> str:
    parts = [p for p in re.split(r"[^a-zA-Z0-9]+", raw) if p]
    return "".join(p[:1].upper() + p[1:] for p in parts) or "Workflow"


def _to_camel(raw: str) -> str:
    pascal = _to_pascal(raw)
    return pascal[:1].lower() + pascal[1:]


def _ts_prop_key(name: str) -> str:
    if re.match(r"^[a-zA-Z_$][a-zA-Z0-9_$]*$", name):
        return name
    return repr(name)

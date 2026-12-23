"""
Query validator and normalizer.

Validates incoming JSONQuery against the graph schema and normalizes
filters/order into structured format.
"""

from __future__ import annotations

from typing import Any, List, Optional, Tuple

from .query_types import (
    JSONQuery,
    NormalizedExpandNode,
    NormalizedFilter,
    NormalizedInlineNode,
    NormalizedOrder,
    NormalizedQuery,
    NormalizedSelectionNode,
    SelectionNode,
)


# Supported filter operators.
#
# `or_null` (ADR platform/014) is the missing counterpart of `isnull`:
# `field__or_null: value` → `field = value OR field IS NULL`. It expresses the
# platform tenancy semantics — "the system row (`company_id IS NULL`) plus my
# own company's rows, in ONE ordered/paginated slice". Stitching two queries
# on the client is banned: it breaks ordering and pagination.
SUPPORTED_OPS = {"eq", "in", "icontains", "gte", "lte", "isnull", "or_null", "contains", "has"}
#
# 🪤 The Django-style key split below is `rsplit("__", 1)` — on the DOUBLE
# underscore — so an operator name containing a SINGLE underscore survives it
# intact ("company_id__or_null" → "company_id" + "or_null"). An operator name
# containing "__" would not, and would need matching on the full suffix first.

# ADR platform/015 — the column that carries "this row is alive". A selection
# over a model that has it returns only live rows unless the caller opted out.
ACTIVE_FIELD = "is_active"


def _mentions_active(filters: list[NormalizedFilter]) -> bool:
    """True when the caller named `is_active` themselves, with ANY operator.

    ADR platform/015 rule 2: an explicit mention (`is_active: false`,
    `is_active__in: [true, false]`, `is_active__isnull: true`, …) turns the
    platform default OFF entirely rather than AND-ing with it — otherwise
    `is_active: false` would be self-contradicting and always return nothing.
    """
    return any(f.field == ACTIVE_FIELD for f in filters)


class QueryValidator:
    """
    Validates and normalizes JSON queries against the graph schema.

    Usage:
        validator = QueryValidator(graph)
        errors, normalized = validator.validate_and_normalize(query)
    """

    def __init__(self, graph: dict):
        """
        Initialize validator with graph schema.

        Args:
            graph: Compiled graph JSON (from GraphCompiler or hardcoded)
        """
        self.graph = graph
        self.entities = graph.get("entities", {})

    def validate_and_normalize(
        self, query: JSONQuery
    ) -> tuple[list[str], NormalizedQuery | None]:
        """
        Validate and normalize the query.

        Returns:
            Tuple of (errors, normalized_query).
            If errors is non-empty, normalized_query is None.
        """
        errors: list[str] = []

        # Check entity exists
        if query.entity not in self.entities:
            errors.append(f"Entity '{query.entity}' not found")
            return errors, None

        entity_def = self.entities[query.entity]

        # Normalize and validate root filters
        root_filters, filter_errors = self._normalize_and_validate_filters(
            query.filters, entity_def, f"{query.entity}"
        )
        errors.extend(filter_errors)

        # Normalize and validate selection
        normalized_select, select_errors = self._normalize_selection(
            query.select, entity_def, f"{query.entity}", query.entity
        )
        errors.extend(select_errors)

        if errors:
            return errors, None

        # ADR platform/015 rule 2 — "explicit beats implicit". At the ROOT the
        # caller's filters arrive in `query.filters`, NOT in `query.select.filters`
        # (see `api/router.py::_execute_queries`), so the mention has to be
        # re-checked here: `_normalize_selection` only ever saw the (empty)
        # select-level filters and would have left the flag False.
        if _mentions_active(root_filters):
            normalized_select.include_inactive = True

        return errors, NormalizedQuery(
            action=query.action,
            entity=query.entity,
            filters=root_filters,
            select=normalized_select,
        )

    def _normalize_and_validate_filters(
        self, raw_filters: dict[str, Any], entity_def: dict, path: str
    ) -> tuple[list[NormalizedFilter], list[str]]:
        """
        Parse and validate filters.

        Input: {"name__icontains": "test", "id__in": [1,2]}
        Output: [NormalizedFilter(field="name", op="icontains", value="test"), ...]
        """
        filters: list[NormalizedFilter] = []
        errors: list[str] = []
        fields_def = entity_def.get("fields", {})

        for key, value in raw_filters.items():
            # Support two filter formats:
            # 1. Django-style: {"field__op": value}  e.g. {"name__icontains": "test"}
            # 2. Nested dict: {"field": {"op": value}}  e.g. {"name": {"icontains": "test"}}
            if isinstance(value, dict) and len(value) == 1:
                nested_op = next(iter(value))
                if nested_op in SUPPORTED_OPS:
                    field_name = key
                    op = nested_op
                    value = value[nested_op]
                else:
                    # Not an operator dict, treat as eq with dict value
                    field_name = key
                    op = "eq"
            elif "__" in key:
                parts = key.rsplit("__", 1)
                field_name = parts[0]
                op = parts[1]
            else:
                field_name = key
                op = "eq"

            # Validate field exists
            if field_name not in fields_def:
                # Check if this is a cross-entity filter (relation__field pattern)
                # e.g. "company_items__assortment" = true, or "company_items__assortment__in" = [...]
                if "__" in field_name:
                    # field_name already contains __ (e.g. "company_items__assortment")
                    # op was split off correctly; pass through for service to resolve
                    if op in SUPPORTED_OPS:
                        filters.append(NormalizedFilter(field=field_name, op=op, value=value))
                    else:
                        errors.append(f"{path}: operator '{op}' not supported")
                    continue
                elif op not in SUPPORTED_OPS and "__" in key:
                    # key was "relation__field", rsplit gave field_name=relation, op=field
                    # Treat as cross-entity filter with eq operator
                    filters.append(NormalizedFilter(field=key, op="eq", value=value))
                    continue
                else:
                    errors.append(f"{path}: field '{field_name}' not found")
                    continue

            # Validate operator is supported
            if op not in SUPPORTED_OPS:
                errors.append(f"{path}: operator '{op}' not supported")
                continue

            # Validate operator is allowed for this field
            field_def = fields_def[field_name]
            allowed_ops = field_def.get("filters", [])
            if op not in allowed_ops:
                errors.append(
                    f"{path}: operator '{op}' not allowed for field '{field_name}' "
                    f"(allowed: {allowed_ops})"
                )
                continue

            filters.append(NormalizedFilter(field=field_name, op=op, value=value))

        return filters, errors

    def _normalize_and_validate_order(
        self, raw_order: list[str], entity_def: dict, path: str
    ) -> tuple[list[NormalizedOrder], list[str]]:
        """
        Parse and validate order.

        Input: ["-created_at", "name"]
        Output: [NormalizedOrder(field="created_at", dir="desc"), ...]
        """
        order: list[NormalizedOrder] = []
        errors: list[str] = []
        fields_def = entity_def.get("fields", {})

        for item in raw_order:
            if item.startswith("-"):
                field_name = item[1:]
                direction = "desc"
            else:
                field_name = item
                direction = "asc"

            # Validate field exists
            if field_name not in fields_def:
                errors.append(f"{path}: order field '{field_name}' not found")
                continue

            # Validate field is sortable
            field_def = fields_def[field_name]
            if not field_def.get("sortable", False):
                errors.append(f"{path}: field '{field_name}' is not sortable")
                continue

            order.append(NormalizedOrder(field=field_name, dir=direction))

        return order, errors

    def _find_expand_target_entity(
        self, expand_name: str, entity_name: str, fields_def: dict
    ) -> tuple[str | None, str | None]:
        """
        Find target entity for expand from the FK's RESOLVED target — set
        exactly once, deterministically, by `resolve_fk_targets()`
        (`core/fk_resolution.py`) when the full cross-service graph is
        assembled (`Gateway._discover_schemas`), by matching the FK's target
        TABLE against every registered entity's own table. Never a guess
        from a name.

        There used to be a second step here: if the FK's `target_entity`
        didn't name a registered entity, fall back to guessing one from the
        `expand_name` the CALLER happened to type (`"item"` ->
        `f"{entity_name}Item"` / `"Item"` / `"CompanyItem"`), checked against
        the entire cross-service entity set. That fallback is why
        `{"StockBalance": {"expand": {"item": [...]}}}` used to silently
        return `catalogue.Item` instead of `wherehouse.WarehouseItem` for
        `item_id=1` — no error, just a different service's row, because
        `catalogue.Item` happens to also be a registered entity named
        "Item". A guess that can't tell which SERVICE it should be looking
        in is only accidentally right on a 400+-entity graph. It has been
        deleted outright, not narrowed — see the module docstring in
        `core/fk_resolution.py` for the full incident. If the FK cannot be
        resolved unambiguously, this returns `(fk_field, None)` and the
        caller (`_normalize_selection`, below) turns that into a hard
        validation error naming the entity, field, and table — never a
        best-effort guess.

        Returns:
            Tuple of (fk_field, target_entity). `fk_field` is None only if
            `{expand_name}_id` isn't even a field on this entity;
            `target_entity` is None if the FK exists but couldn't be
            resolved to exactly one entity.
        """
        # FK field name (e.g., "make" -> "make_id")
        fk_field = f"{expand_name}_id"

        # Check if FK field exists
        if fk_field not in fields_def:
            return None, None

        field_def = fields_def[fk_field]
        fk_meta = field_def.get("fk") or {}
        target = fk_meta.get("target_entity")
        if target and target in self.entities:
            return fk_field, target

        return fk_field, None

    @staticmethod
    def _unresolved_expand_error(
        path: str, expand_name: str, entity_name: str, fk_field: str, fields_def: dict
    ) -> str:
        """Build a loud, specific error for an FK that `resolve_fk_targets()`
        could not resolve to exactly one entity — names the entity, the
        field, and the table it could not resolve (never a silent guess;
        see `_find_expand_target_entity` above and `core/fk_resolution.py`).
        """
        fk_meta = (fields_def.get(fk_field) or {}).get("fk") or {}
        target_table = fk_meta.get("target_table")
        candidates = fk_meta.get("target_candidates")

        if candidates:
            reason = (
                f"table '{target_table}' is backed by {len(candidates)} "
                f"registered entities {candidates} — ambiguous"
            )
        elif target_table:
            reason = f"table '{target_table}' is not backed by any registered entity"
        else:
            reason = "no target table on record for this FK"

        return (
            f"{path}: expand '{expand_name}' on {entity_name}.{fk_field} — "
            f"could not resolve target entity ({reason})"
        )

    def _resolve_inline_target(
        self, inline_name: str, current_entity: str
    ) -> tuple[str | None, str | None]:
        """
        Find target entity and FK field for inline hasMany relation.

        For inline name "property", resolves to entity "Property" and finds
        which FK field in Property points back to current_entity.

        Returns:
            Tuple of (fk_field, target_entity) or (None, None) if not found
        """
        # Resolve entity name from inline key (same convention as expand)
        inline_capitalized = inline_name.replace("_", " ").title().replace(" ", "")
        candidates = [
            inline_capitalized,
            f"{current_entity}{inline_capitalized}",
        ]

        target_entity = None
        for candidate in candidates:
            if candidate in self.entities:
                target_entity = candidate
                break

        if not target_entity:
            return None, None

        # Find FK field in target entity that points to current entity
        target_fields = self.entities[target_entity].get("fields", {})
        matching_fk: list[str] = []
        for field_name, field_def in target_fields.items():
            fk = field_def.get("fk")
            if fk and fk.get("target_entity") == current_entity:
                matching_fk.append(field_name)

        if len(matching_fk) == 1:
            return matching_fk[0], target_entity

        # 0 or >1 FK — ambiguous or not found
        return None, None

    def _normalize_selection(
        self, selection: SelectionNode, entity_def: dict, path: str, entity_name: str = ""
    ) -> tuple[NormalizedSelectionNode, list[str]]:
        """
        Recursively normalize and validate a selection node.
        """
        errors: list[str] = []
        fields_def = entity_def.get("fields", {})
        relations_def = entity_def.get("relations", {})

        # Validate requested fields exist
        validated_fields: list[str] = []
        for field_name in selection.fields:
            if field_name not in fields_def:
                errors.append(f"{path}: field '{field_name}' not found")
            else:
                validated_fields.append(field_name)

        # Normalize filters
        normalized_filters, filter_errors = self._normalize_and_validate_filters(
            selection.filters, entity_def, path
        )
        errors.extend(filter_errors)

        # Normalize order
        normalized_order, order_errors = self._normalize_and_validate_order(
            selection.order, entity_def, path
        )
        errors.extend(order_errors)

        # Validate aggregation (group_by + aggregate). Only real model fields are
        # addressable; unknown ones are a client error (400), never silent SQL.
        normalized_group_by: list[str] = []
        for name in selection.group_by:
            if name not in fields_def:
                errors.append(f"{path}: group_by field '{name}' not found")
            else:
                normalized_group_by.append(name)

        normalized_aggregate = []
        for spec in selection.aggregate:
            if spec.fn == "count" and not spec.field:
                normalized_aggregate.append(spec)
            elif not spec.field:
                errors.append(f"{path}: aggregate '{spec.fn}' requires a field")
            elif spec.field not in fields_def:
                errors.append(f"{path}: aggregate field '{spec.field}' not found")
            else:
                normalized_aggregate.append(spec)

        # Normalize expand (belongsTo relations)
        normalized_expand: dict[str, NormalizedExpandNode] = {}
        for expand_name, expand_config in selection.expand.items():
            # Find FK field and target entity
            fk_field, target_entity = self._find_expand_target_entity(
                expand_name, entity_name, fields_def
            )

            # A cross-service ref DECLARED on the model (`__cross_refs__` /
            # viewset `relations`, kind="ref", cardinality="one") is just as
            # much a belongsTo edge as a DB foreign key — the only difference
            # is that no physical FK can exist, because the target lives in
            # another service's database (project rule: no cross-DB FKs). Such
            # a column therefore carries no `fk` metadata at all, and
            # `expand` used to reject it outright ("no target table on record
            # for this FK") even though the same edge resolved fine when
            # spelled `relations` — two spellings, one edge, two answers.
            #
            # 🔑 This is NOT the deleted name-guessing fallback (see
            # `_find_expand_target_entity` and `core/fk_resolution.py`): it
            # reads a target a DEVELOPER declared explicitly next to the
            # entity, never one inferred from how the caller spelled the
            # expand key. If nothing is declared, the loud error below still
            # stands. Only `cardinality="one"` qualifies — a "many" relation
            # is not a belongsTo and stays with `relations`/`inline`.
            # Column in the target that the FK points at. A physical FK always
            # lands on the target's key; a DECLARED ref may name any column via
            # `ref.to_field` — the same value `relations` already honours.
            expand_to_field = "id"

            if not target_entity:
                declared = relations_def.get(expand_name) or {}
                if declared.get("kind") == "ref" and declared.get("cardinality") == "one":
                    declared_target = declared.get("target")
                    declared_ref = declared.get("ref") or {}
                    declared_from = declared_ref.get("from_field")
                    if (
                        declared_target in self.entities
                        and declared_from in fields_def
                    ):
                        fk_field, target_entity = declared_from, declared_target
                        # 🔑 `to_field` travels WITH the edge. Dropping it here
                        # (and hardcoding "id" in the planner) would build a
                        # correct-looking plan that matched the wrong column —
                        # silently wrong data, not an error. Same default as
                        # `planner._resolve_relation_mapping`.
                        expand_to_field = declared_ref.get("to_field") or "id"

            if not fk_field:
                errors.append(
                    f"{path}: expand '{expand_name}' - нет ни FK-поля "
                    f"'{expand_name}_id', ни объявленного relation "
                    f"kind=ref/cardinality=one с именем '{expand_name}'"
                )
                continue

            if not target_entity:
                errors.append(
                    self._unresolved_expand_error(path, expand_name, entity_name, fk_field, fields_def)
                )
                continue

            # Validate requested fields exist in target entity
            target_entity_def = self.entities[target_entity]
            target_fields_def = target_entity_def.get("fields", {})

            # A declared `to_field` naming a column the target does not have is
            # a developer error in the model, and it must be LOUD: matching on a
            # missing column yields empty joins, not an error.
            if expand_to_field not in target_fields_def:
                errors.append(
                    f"{path}: expand '{expand_name}' - объявленный relation "
                    f"указывает to_field '{expand_to_field}', которого нет в "
                    f"{target_entity}"
                )
                continue

            # Get fields from expand config
            expand_fields = expand_config.fields if hasattr(expand_config, 'fields') else expand_config
            # ADR platform/015: the long form `{"fields": [...],
            # "include_inactive": true}` opts this expand out of the live-only
            # default; the short list form never does.
            expand_include_inactive = bool(getattr(expand_config, "include_inactive", False))

            validated_expand_fields: list[str] = []
            for field_name in expand_fields:
                if field_name not in target_fields_def:
                    errors.append(f"{path}.{expand_name}: field '{field_name}' not found in {target_entity}")
                else:
                    validated_expand_fields.append(field_name)

            # Ensure FK field is in selected fields (needed for joining)
            if fk_field not in validated_fields:
                validated_fields.append(fk_field)

            normalized_expand[expand_name] = NormalizedExpandNode(
                fields=validated_expand_fields,
                fk_field=fk_field,
                target_entity=target_entity,
                to_field=expand_to_field,
                include_inactive=expand_include_inactive,
            )

        # Recursively validate relations
        normalized_relations: dict[str, NormalizedSelectionNode] = {}
        for relation_name, relation_selection in selection.relations.items():
            # Check relation exists
            if relation_name not in relations_def:
                errors.append(f"{path}: relation '{relation_name}' not found")
                continue

            relation_def = relations_def[relation_name]

            # Polymorphic relation: target is per-row (from a type column), so
            # there's no single target entity. Validate the selection loosely —
            # a requested field must exist in AT LEAST ONE allowed target
            # (Property.name vs Person.first_name legitimately differ). Use the
            # union of allowed targets' fields as the validation surface.
            if relation_def.get("kind") == "polymorphic":
                poly = relation_def.get("polymorphic", {})
                targets = [t for t in poly.get("targets", []) if t in self.entities]
                if not targets:
                    errors.append(
                        f"{path}.{relation_name}: polymorphic targets "
                        f"{poly.get('targets')} not in graph"
                    )
                    continue
                union_fields: dict = {}
                for t in targets:
                    union_fields.update(self.entities[t].get("fields", {}))
                pseudo_def = {"fields": union_fields, "relations": {}}
                nested_normalized, nested_errors = self._normalize_selection(
                    relation_selection, pseudo_def, f"{path}.{relation_name}", targets[0]
                )
                errors.extend(nested_errors)
                normalized_relations[relation_name] = nested_normalized
                continue

            target_entity_name = relation_def.get("target")

            # Check target entity exists
            if target_entity_name not in self.entities:
                errors.append(
                    f"{path}.{relation_name}: target entity '{target_entity_name}' not found"
                )
                continue

            target_entity_def = self.entities[target_entity_name]

            # Recursively normalize nested selection
            nested_normalized, nested_errors = self._normalize_selection(
                relation_selection, target_entity_def, f"{path}.{relation_name}", target_entity_name
            )
            errors.extend(nested_errors)
            normalized_relations[relation_name] = nested_normalized

        # Normalize inline (hasMany FK relations)
        normalized_inline: dict[str, NormalizedInlineNode] = {}
        for inline_name, inline_selection in selection.inline.items():
            fk_field, target_entity = self._resolve_inline_target(
                inline_name, entity_name
            )

            if not target_entity:
                errors.append(
                    f"{path}: inline '{inline_name}' - could not resolve target entity"
                )
                continue

            if not fk_field:
                errors.append(
                    f"{path}: inline '{inline_name}' - no FK field pointing to {entity_name} "
                    f"found in {target_entity}"
                )
                continue

            target_entity_def = self.entities[target_entity]

            # Recursively normalize the inline sub-query (supports nested inline/expand)
            inline_normalized, inline_errors = self._normalize_selection(
                inline_selection, target_entity_def,
                f"{path}.inline.{inline_name}", target_entity
            )
            errors.extend(inline_errors)

            normalized_inline[inline_name] = NormalizedInlineNode(
                target_entity=target_entity,
                fk_field=fk_field,
                select=inline_normalized,
            )

        return (
            NormalizedSelectionNode(
                fields=validated_fields,
                filters=normalized_filters,
                order=normalized_order,
                limit=selection.limit,
                offset=selection.offset,
                relations=normalized_relations,
                expand=normalized_expand,
                inline=normalized_inline,
                aggregate=normalized_aggregate,
                group_by=normalized_group_by,
                # ADR platform/015: the explicit switch, OR an explicit mention
                # of `is_active` among this node's own filters (rule 2).
                include_inactive=(
                    selection.include_inactive or _mentions_active(normalized_filters)
                ),
            ),
            errors,
        )

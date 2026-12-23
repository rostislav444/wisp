"""
Response assembler - combines step results into final response.

Handles:
- Attaching child results to parent items
- Building pagination wrappers
- Creating the final response structure
- Optional camelCase conversion for JSON output
"""

from __future__ import annotations

from typing import Any

from ..core.query_types import InternalQueryResponse, PaginationInfo
from ..core.utils import convert_keys_to_camel
from .planner import PlanStep


class ResponseAssembler:
    """
    Assembles final response from step results.

    Usage:
        assembler = ResponseAssembler()
        response = assembler.assemble(steps, results)

        # With camelCase conversion:
        response = assembler.assemble(steps, results, camel_case=True)
    """

    def assemble(
        self,
        steps: list[PlanStep],
        results: dict[str, InternalQueryResponse],
        camel_case: bool = False,
    ) -> dict[str, Any]:
        """
        Assemble final response from execution results.

        ONE shape, always: `{"data": {"items": [...], "pagination": {...}}}`.

        🪤 This method used to take `is_single` and, when the root filters
        happened to contain `id__eq`, return `{"data": <bare object>}` instead.
        ADR platform/014 removed that branch: a contract whose SHAPE depends on
        a filter VALUE is a bug generator ("it broke when exactly one row
        matched"), and universal viewers/generators had to special-case it for
        nothing. Callers that want a single record take `items[0]`.

        Args:
            steps: List of executed PlanSteps
            results: Dict mapping step.id to InternalQueryResponse
            camel_case: If True, convert all keys to camelCase in response

        Returns:
            Final response dict with "data" key
        """
        # Build step lookup by ID
        step_map = {step.id: step for step in steps}

        # Find root step (no depends_on)
        root_step = next((s for s in steps if s.depends_on is None), None)
        if not root_step:
            return {"data": None}

        # Get root result
        root_result = results.get(root_step.id)
        if not root_result:
            return {"data": None}

        # CRITICAL: Convert ALL step results to mutable dicts ONCE
        # This ensures we modify the same objects throughout assembly
        mutable_results: dict[str, list[dict]] = {}
        for step_id, result in results.items():
            mutable_results[step_id] = [dict(item) for item in result.items]

        # Process child steps in reverse dependency order (deepest first)
        child_steps = [s for s in steps if s.depends_on is not None]
        child_steps = self._sort_by_depth(child_steps, step_map)

        for step in child_steps:
            self._attach_children(step, step_map, results, mutable_results)

        # Get the root items (now with all nested relations attached)
        root_items = mutable_results[root_step.id]

        # Build final response — single code path, list envelope always.
        pagination = PaginationInfo(
            total=root_result.total,
            limit=root_result.limit,
            offset=root_result.offset,
            has_next=self._has_next(root_result),
        )
        items = root_items
        if camel_case:
            items = convert_keys_to_camel(items)
        return {
            "data": {
                "items": items,
                "pagination": pagination.model_dump(),
            }
        }

    def _sort_by_depth(
        self,
        steps: list[PlanStep],
        step_map: dict[str, PlanStep],
    ) -> list[PlanStep]:
        """Sort steps by depth (deepest first)."""

        def get_depth(step: PlanStep) -> int:
            depth = 0
            current = step
            while current.depends_on:
                depth += 1
                current = step_map.get(current.depends_on)
                if current is None:
                    break
            return depth

        return sorted(steps, key=get_depth, reverse=True)

    def _attach_children(
        self,
        step: PlanStep,
        step_map: dict[str, PlanStep],
        results: dict[str, InternalQueryResponse],
        mutable_results: dict[str, list[dict]],
    ):
        """
        Attach child results to parent items.

        Modifies mutable_results in place.

        For two-hop relations (provider), uses link_through_step to map
        child items back to the original parent.
        """
        if not step.attach_as:
            return

        # Determine the actual parent step to attach to
        if step.attach_to_step_id:
            # Two-hop relation: attach to original parent, not depends_on
            parent_step = step_map.get(step.attach_to_step_id)
        elif step.depends_on:
            parent_step = step_map.get(step.depends_on)
        else:
            return

        if not parent_step:
            return

        child_result = results.get(step.id)
        if not child_result:
            return

        # Get parent items from mutable results (these are the objects we modify)
        parent_items = mutable_results.get(parent_step.id, [])
        # Get child items from mutable results (already converted to dicts)
        child_items = mutable_results.get(step.id, [])

        # Handle two-hop relations (through an intermediate step like Relationship)
        if step.attach_to_step_id and step.link_through_step_id and step.link_field:
            self._attach_via_link(
                step, parent_step, parent_items, child_items, mutable_results
            )
            return

        # Polymorphic branch: several steps share one attach_as (one per target
        # entity). Each attaches ONLY to parents whose type column matches this
        # branch; it must NOT overwrite/null-out parents served by another branch.
        if step.is_polymorphic:
            children_by_key: dict[Any, dict] = {}
            match_field = step.child_match_field or "id"
            for child in child_items:
                key = child.get(match_field)
                if key is not None:
                    children_by_key.setdefault(str(key), child)
            for parent_item in parent_items:
                # only touch parents of THIS branch's type
                if str(parent_item.get(step.poly_type_field)) != str(step.poly_type_value):
                    continue
                pid = parent_item.get(step.poly_id_field)
                parent_item[step.attach_as] = children_by_key.get(
                    str(pid) if pid is not None else None)
            return

        # Standard single-hop attachment
        # Build index of children by match field.
        #
        # 🔑 Keys are normalized with `str()` — the SAME convention the
        # polymorphic branch (above) and `_attach_via_link` (below, "Use
        # string keys for consistency") already follow. This branch was the
        # only one comparing raw values, which silently broke every
        # cross-service ref whose id column type differs from its target's:
        # `StockDocument.counterparty_id` is String(64) (no cross-DB FK is
        # possible — separate service databases), while
        # `company.Counterparty.id` is Integer, so `"5" != 5` and the
        # relation attached `null` on every row even though the child query
        # had fetched the right counterparty. The filter side already
        # coerces (`_coerce_filter_value` turns "5" into 5 for an integer
        # column), so the fetch was correct and only this index disagreed.
        #
        # Normalizing here rather than casting per-relation keeps the rule
        # in ONE place for every ref, instead of a type-map each new
        # cross-service link would have to remember to update.
        children_by_key: dict[Any, list[dict]] = {}
        if step.child_match_field:
            for child in child_items:
                key = child.get(step.child_match_field)
                if key is not None:
                    children_by_key.setdefault(str(key), []).append(child)

        # Attach to each parent item (modifying the mutable dict)
        for parent_item in parent_items:
            parent_key = parent_item.get(step.parent_key_field)
            parent_key_str = str(parent_key) if parent_key is not None else None
            children = children_by_key.get(parent_key_str, [])

            if step.cardinality == "one":
                # Attach single item or null
                parent_item[step.attach_as] = children[0] if children else None
            else:
                # Attach list directly (no pagination wrapper for nested relations)
                parent_item[step.attach_as] = children

    def _attach_via_link(
        self,
        step: PlanStep,
        parent_step: PlanStep,
        parent_items: list[dict],
        child_items: list[dict],
        mutable_results: dict[str, list[dict]],
    ):
        """
        Attach children to parents via an intermediate linking step.

        Used for two-hop provider relations like:
        Company → Relationship → Property

        The link step (Relationship) contains both:
        - link_field (e.g., subject_id) → parent ID
        - parent_key_field (e.g., object_id) → child ID
        """
        # Get link items (e.g., Relationship records)
        link_items = mutable_results.get(step.link_through_step_id, [])

        # Build mapping: child_id → parent_id
        # Using link step: parent_key_field (object_id) → link_field (subject_id)
        # Note: IDs in Relationship are strings, but entity IDs may be integers
        # Use string keys for consistency
        child_to_parent: dict[str, str] = {}
        for link_item in link_items:
            child_id = link_item.get(step.parent_key_field)  # e.g., object_id
            parent_id = link_item.get(step.link_field)       # e.g., subject_id
            if child_id is not None and parent_id is not None:
                child_to_parent[str(child_id)] = str(parent_id)

        # Group children by their parent
        children_by_parent: dict[str, list[dict]] = {}

        for child in child_items:
            child_key = child.get(step.child_match_field)  # e.g., Property.id
            if child_key is None:
                continue
            parent_id = child_to_parent.get(str(child_key))
            if parent_id is not None:
                if parent_id not in children_by_parent:
                    children_by_parent[parent_id] = []
                children_by_parent[parent_id].append(child)

        # Attach to each parent item
        for parent_item in parent_items:
            parent_key = parent_item.get("id")  # Parent key is typically "id"
            parent_key_str = str(parent_key) if parent_key is not None else None

            if step.cardinality == "one":
                children = children_by_parent.get(parent_key_str, [])
                parent_item[step.attach_as] = children[0] if children else None
            else:
                children = children_by_parent.get(parent_key_str, [])
                parent_item[step.attach_as] = children

    def _has_next(self, result: InternalQueryResponse) -> bool:
        """Check if there are more items after current page."""
        if result.limit is None:
            return False
        return result.total > result.offset + len(result.items)

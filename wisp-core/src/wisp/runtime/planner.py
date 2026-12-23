"""
Query planner - builds execution DAG from normalized query.

The planner analyzes the query and creates a series of PlanSteps
that can be executed in dependency order.
"""

from __future__ import annotations


from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from ..core.query_types import (
    AggregateSpec,
    NormalizedExpandNode,
    NormalizedFilter,
    NormalizedInlineNode,
    NormalizedOrder,
    NormalizedQuery,
    NormalizedSelectionNode,
)


@dataclass
class PlanStep:
    """
    A single step in the execution plan.

    Each step represents a fetch operation from a service.
    Steps can depend on other steps (via depends_on) to form a DAG.
    """
    id: str
    entity: str
    service: str

    # Filters
    filters: list[NormalizedFilter]  # Client filters (normalized)
    guard: list[NormalizedFilter] = field(default_factory=list)  # IAM mandatory filters

    # Selection
    select_fields: list[str] = field(default_factory=list)
    order: list[NormalizedOrder] = field(default_factory=list)
    limit: Optional[int] = None
    offset: int = 0

    # Dependency and attachment
    depends_on: Optional[str] = None  # ID of parent step (for filters)
    parent_key_field: Optional[str] = None  # Field to extract from parent results
    child_match_field: Optional[str] = None  # Field in this entity to match against parent keys
    attach_as: Optional[str] = None  # Name of relation in response
    cardinality: Literal["one", "many"] | None = None

    # For two-hop relations (provider): attach to a different step than depends_on
    attach_to_step_id: Optional[str] = None  # Step to attach results to (if different from depends_on's parent)
    link_through_step_id: Optional[str] = None  # Intermediate step that links this to attach_to
    link_field: Optional[str] = None  # Field in intermediate step that links to attach_to (e.g., subject_id)

    # For expand (belongsTo) relations: reverse lookup by FK
    is_expand: bool = False  # True if this is an expand step (parent lookup)
    expand_fk_field: Optional[str] = None  # FK field in parent entity (e.g., "make_id")

    # For inline (hasMany) relations: forward lookup by FK in child
    is_inline: bool = False  # True if this is an inline step (children lookup)

    # For polymorphic relations (id+type pair). One step per target entity.
    is_polymorphic: bool = False        # True if this step serves one poly branch
    poly_type_field: Optional[str] = None   # discriminator column in PARENT (e.g. object_type)
    poly_type_value: Optional[str] = None   # the type value this step serves (e.g. "Property")
    poly_id_field: Optional[str] = None     # id column in PARENT (e.g. object_id)

    # Server-side aggregation (root step only). Empty → ordinary row fetch.
    aggregate: list[AggregateSpec] = field(default_factory=list)
    group_by: list[str] = field(default_factory=list)

    # ADR platform/015 — visibility. False (the default) means this step
    # fetches ONLY live rows: the service adds `is_active IS NOT FALSE` when
    # the model has the column. Every step carries it independently — root,
    # relation, expand, inline, provider hop — so the default holds on every
    # path, and an opt-out on one node never leaks to its siblings.
    include_inactive: bool = False

    def get_all_filters(self) -> list[NormalizedFilter]:
        """Get combined client filters and guard filters."""
        return self.filters + self.guard


class QueryPlanner:
    """
    Builds execution plan from normalized query.

    Usage:
        planner = QueryPlanner(graph)
        steps = planner.plan(normalized_query)
    """

    def __init__(self, graph: dict):
        """
        Initialize planner with graph schema.

        Args:
            graph: Compiled supergraph JSON
        """
        self.graph = graph
        self.entities = graph.get("entities", {})
        self.services = graph.get("services", {})
        self._step_counter = 0

    def _next_step_id(self, entity: str) -> str:
        """Generate unique step ID."""
        self._step_counter += 1
        return f"step_{entity.lower()}_{self._step_counter}"

    def plan(self, query: NormalizedQuery) -> list[PlanStep]:
        """
        Build execution plan from normalized query.

        Args:
            query: Validated and normalized query

        Returns:
            List of PlanSteps in dependency order (root first)
        """
        self._step_counter = 0
        steps: list[PlanStep] = []

        # Get root entity definition
        entity_def = self.entities.get(query.entity)
        if not entity_def:
            raise ValueError(f"Entity '{query.entity}' not found in graph")

        # Create root step
        root_step = self._create_step(
            entity_name=query.entity,
            entity_def=entity_def,
            selection=query.select,
            filters=query.filters,
            parent_step_id=None,
            attach_as=None,
            cardinality=None,
            parent_key_field=None,
            child_match_field=None,
            required_fields=[],  # No extra required fields for root
        )
        steps.append(root_step)

        # Plan everything hanging off the root selection.
        #
        # 🔑 ONE call, not three. `_plan_relations` is not only about
        # `relations`: after walking them it plans `expand` and `inline` FOR THE
        # LEVEL IT WAS GIVEN (see its tail). That tail is the ONLY source of
        # expand/inline steps at every nested level, so it cannot be removed —
        # which made the extra `_plan_expand(query.select, root_step)` and
        # `_plan_inline(query.select, root_step)` that used to sit here a pure
        # duplicate of the SAME root-level work: two identical steps, both
        # executed (`PlanExecutor.execute` runs every step and does not
        # deduplicate), the second attach silently overwriting the first with
        # identical data. Results were right; every list screen with an expand
        # paid 2× the service round-trips for it.
        self._plan_relations(
            selection=query.select,
            parent_entity_def=entity_def,
            parent_step=root_step,
            steps=steps,
        )

        return steps

    def _create_step(
        self,
        entity_name: str,
        entity_def: dict,
        selection: NormalizedSelectionNode,
        filters: list[NormalizedFilter],
        parent_step_id: Optional[str],
        attach_as: Optional[str],
        cardinality: Literal["one", "many"] | None,
        parent_key_field: Optional[str],
        child_match_field: Optional[str],
        required_fields: list[str],
    ) -> PlanStep:
        """Create a single plan step."""
        service_name = entity_def.get("service")

        # Start with user-requested fields
        fields = list(selection.fields)

        # Add entity keys (always needed for linking)
        keys = entity_def.get("keys", ["id"])
        for key in keys:
            if key not in fields:
                fields.append(key)

        # Add child_match_field (needed for parent to link to us)
        if child_match_field and child_match_field not in fields:
            fields.append(child_match_field)

        # Add any extra required fields (for chaining to next level)
        for rf in required_fields:
            if rf not in fields:
                fields.append(rf)

        return PlanStep(
            id=self._next_step_id(entity_name),
            entity=entity_name,
            service=service_name,
            filters=filters,
            select_fields=fields,
            order=selection.order,
            limit=selection.limit,
            offset=selection.offset,
            depends_on=parent_step_id,
            parent_key_field=parent_key_field,
            child_match_field=child_match_field,
            attach_as=attach_as,
            cardinality=cardinality,
            # Aggregation rides on the step's own selection. Meaningful only on
            # the root entity; nested relation selections carry none.
            aggregate=list(selection.aggregate),
            group_by=list(selection.group_by),
            # ADR platform/015 — the node's own visibility decision (explicit
            # `include_inactive`, or an explicit `is_active` filter the
            # validator already folded into this flag).
            include_inactive=selection.include_inactive,
        )

    def _plan_relations(
        self,
        selection: NormalizedSelectionNode,
        parent_entity_def: dict,
        parent_step: PlanStep,
        steps: list[PlanStep],
    ):
        """
        Plan steps for nested relations.

        Recursively creates PlanSteps for each relation in the selection.
        For provider relations (through Relationship), creates TWO steps:
        1. Fetch Relationship records matching parent IDs
        2. Fetch target entities using IDs from Relationship records
        """
        for relation_name, relation_selection in selection.relations.items():
            relation_def = parent_entity_def.get("relations", {}).get(relation_name)
            if not relation_def:
                continue

            kind = relation_def.get("kind", "")

            # Polymorphic relation: target is per-row (from a type column). Fan
            # out into one step per allowed target entity; each fetches its
            # entity by the parent's id_field, filtered to rows whose type_field
            # equals that entity name. Assembler stitches back per row.
            if kind == "polymorphic":
                poly = relation_def.get("polymorphic", {})
                for target_name in poly.get("targets", []):
                    tdef = self.entities.get(target_name)
                    if not tdef:
                        continue
                    step = self._create_step(
                        entity_name=target_name,
                        entity_def=tdef,
                        selection=relation_selection,
                        filters=list(relation_selection.filters),
                        parent_step_id=parent_step.id,
                        attach_as=relation_name,
                        cardinality="one",
                        parent_key_field=poly["id_field"],       # parent.object_id
                        child_match_field=poly.get("to_field", "id"),
                        required_fields=[poly.get("to_field", "id")],
                    )
                    step.is_polymorphic = True
                    step.poly_type_field = poly["type_field"]    # parent.object_type
                    step.poly_type_value = target_name           # this branch = "Property"
                    step.poly_id_field = poly["id_field"]
                    steps.append(step)
                    # nested relations on a polymorphic branch
                    self._plan_relations(
                        selection=relation_selection,
                        parent_entity_def=tdef,
                        parent_step=step,
                        steps=steps,
                    )
                continue

            target_entity_name = relation_def.get("target")
            target_entity_def = self.entities.get(target_entity_name)
            if not target_entity_def:
                continue

            cardinality = relation_def.get("cardinality", "many")

            # Handle provider relations (two-hop through Relationship)
            if kind == "provider":
                final_step = self._plan_provider_relation(
                    relation_name=relation_name,
                    relation_def=relation_def,
                    relation_selection=relation_selection,
                    parent_entity_def=parent_entity_def,
                    parent_step=parent_step,
                    target_entity_name=target_entity_name,
                    target_entity_def=target_entity_def,
                    cardinality=cardinality,
                    steps=steps,
                )
                if final_step:
                    # Recursively plan nested relations
                    self._plan_relations(
                        selection=relation_selection,
                        parent_entity_def=target_entity_def,
                        parent_step=final_step,
                        steps=steps,
                    )
                continue

            # Handle ref and other relation types (single step)
            parent_key_field, child_match_field, extra_filters, child_required_fields = (
                self._resolve_relation_mapping(
                    relation_def,
                    parent_entity_def,
                    target_entity_def,
                    relation_selection,
                )
            )

            # Combine relation selection filters with any extra filters from relation definition
            combined_filters = list(relation_selection.filters) + extra_filters

            # Create step for this relation
            relation_step = self._create_step(
                entity_name=target_entity_name,
                entity_def=target_entity_def,
                selection=relation_selection,
                filters=combined_filters,
                parent_step_id=parent_step.id,
                attach_as=relation_name,
                cardinality=cardinality,
                parent_key_field=parent_key_field,
                child_match_field=child_match_field,
                required_fields=child_required_fields,
            )
            steps.append(relation_step)

            # Recursively plan nested relations
            self._plan_relations(
                selection=relation_selection,
                parent_entity_def=target_entity_def,
                parent_step=relation_step,
                steps=steps,
            )

        # Plan expand (belongsTo) and inline (hasMany FK) AT THIS LEVEL.
        #
        # 🔑 This tail is what makes `_plan_relations` the single entry point
        # for a selection: because the method recurses into every nested
        # relation (ref, provider, polymorphic branch) with that level's own
        # selection, this tail is the only place a nested `expand`/`inline`
        # ever gets planned. `plan()` therefore calls ONLY `_plan_relations`
        # for the root — calling `_plan_expand`/`_plan_inline` there too would
        # plan the root level a second time (see the note in `plan()`).
        self._plan_expand(
            selection=selection,
            parent_step=parent_step,
            steps=steps,
        )

        self._plan_inline(
            selection=selection,
            parent_step=parent_step,
            steps=steps,
        )

    def _plan_expand(
        self,
        selection: NormalizedSelectionNode,
        parent_step: PlanStep,
        steps: list[PlanStep],
    ):
        """
        Plan steps for expand (belongsTo) relations.

        For each expand, creates a step to fetch parent entities by ID.
        Uses batch fetching: collect unique FK values, query by id IN (...).

        Example: Vehicle with expand: {"make": ["id", "name"]}
        - Extract unique make_id values from Vehicle results
        - Query VehicleMake WHERE id IN (unique_make_ids)
        - Attach make object to each Vehicle based on make_id
        """
        for expand_name, expand_node in selection.expand.items():
            target_entity = expand_node.target_entity
            target_entity_def = self.entities.get(target_entity)
            if not target_entity_def:
                continue

            # Start with requested fields
            fields = list(expand_node.fields)

            # Column the FK points at — the target's own key for a physical FK,
            # or whatever a declared cross-service ref named in `ref.to_field`.
            # The assembler indexes children by exactly this column, so it must
            # be fetched even when the caller did not ask for it.
            match_field = expand_node.to_field or "id"
            if match_field not in fields:
                fields.append(match_field)

            # Keep the key available for downstream linking (nested expands and
            # inline children hang off the target's own id).
            if "id" not in fields:
                fields.append("id")

            # Create expand step
            # Note: filters will be added at execution time (id IN unique_fk_values)
            expand_step = PlanStep(
                id=self._next_step_id(target_entity),
                entity=target_entity,
                service=target_entity_def.get("service"),
                filters=[],  # Will be populated at execution time
                select_fields=fields,
                order=[],
                limit=None,  # Get all matching parents
                offset=0,
                depends_on=parent_step.id,
                parent_key_field=expand_node.fk_field,  # e.g., "make_id" - field to extract from parent
                # Column in the target the FK matches. "id" for a physical FK;
                # a declared ref's `ref.to_field` otherwise — the same value the
                # `relations` spelling of this edge uses
                # (`_resolve_relation_mapping`, kind="ref").
                child_match_field=match_field,
                attach_as=expand_name,  # e.g., "make"
                cardinality="one",  # belongsTo is always one
                is_expand=True,  # Mark as expand step
                expand_fk_field=expand_node.fk_field,  # FK field for reverse lookup
                # ADR platform/015: an expanded parent is a selection like any
                # other — a deactivated parent is "not found", so the row simply
                # carries no expanded object. Opt out per expand with the long
                # form `{"fields": [...], "include_inactive": true}`.
                include_inactive=expand_node.include_inactive,
            )
            steps.append(expand_step)

    def _plan_inline(
        self,
        selection: NormalizedSelectionNode,
        parent_step: PlanStep,
        steps: list[PlanStep],
    ):
        """
        Plan steps for inline (hasMany) FK relations.

        For each inline, creates a step to fetch child entities by FK.
        Uses batch fetching: collect parent IDs, query children WHERE fk_field IN (...).

        Example: Property with inline: {"property": {"fields": ["id", "name"], ...}}
        - Extract unique id values from parent Property results
        - Query Property WHERE parent_id IN (parent_ids) with user filters/limits
        - Attach list of children to each parent based on parent_id → id

        The child's own selection is then handed to `_plan_relations`, so an
        inline child carries `relations`, `expand` and further `inline` on the
        SAME code path as any other branch — see the note at the recursion.
        """
        for inline_name, inline_node in selection.inline.items():
            target_entity = inline_node.target_entity
            target_entity_def = self.entities.get(target_entity)
            if not target_entity_def:
                continue

            # Start with user-requested fields from sub-query
            fields = list(inline_node.select.fields)

            # Always include "id" for linking
            if "id" not in fields:
                fields.append("id")

            # Always include FK field for matching to parent
            if inline_node.fk_field not in fields:
                fields.append(inline_node.fk_field)

            # Create inline step
            inline_step = PlanStep(
                id=self._next_step_id(target_entity),
                entity=target_entity,
                service=target_entity_def.get("service"),
                filters=list(inline_node.select.filters),  # User filters on children
                select_fields=fields,
                order=inline_node.select.order,
                limit=inline_node.select.limit,
                offset=inline_node.select.offset,
                depends_on=parent_step.id,
                parent_key_field="id",                  # Extract parent IDs
                child_match_field=inline_node.fk_field,  # e.g., "parent_id"
                attach_as=inline_name,                   # e.g., "property"
                cardinality="many",                      # hasMany
                is_inline=True,
                # ADR platform/015 — the inline sub-query's own decision.
                include_inactive=inline_node.select.include_inactive,
            )
            steps.append(inline_step)

            # Plan everything hanging off the inline CHILD's own selection.
            #
            # 🔑 ONE call to `_plan_relations`, exactly as `plan()` does for the
            # root — NOT `_plan_expand` + `_plan_inline`. Those two were what
            # sat here, and they are only the TAIL of `_plan_relations`: the
            # `relations` loop at its head never ran for an inline child, so
            # `inline{x{relations{y}}}` planned no step for `y` at all. The
            # query validated (`_normalize_selection` recurses into an inline
            # sub-query in full, relations included), the plan simply had no
            # step for it, and the response came back without `y` — no error,
            # no empty list, nothing. Silent loss is the one outcome this
            # planner must never produce.
            #
            # Nothing about the child level is special: `depends_on` /
            # `attach_as` linking, the two-hop provider hop
            # (`attach_to_step_id` + `link_through_step_id`), and the
            # polymorphic fan-out all key off step ids, and both the executor
            # (topological sort over `depends_on`) and the assembler (depth
            # sort, then attach by `depends_on` / `attach_to_step_id`) are
            # depth-agnostic. So an inline child gets relations by the SAME
            # code path as any other branch, rather than a second
            # inline-flavoured implementation that would drift.
            #
            # This does not resurrect the duplicate the dedup wave removed
            # (see the notes in `plan()` and at the tail of `_plan_relations`):
            # `_plan_relations` ends by planning expand+inline for the level it
            # was handed, so the two calls that used to be here are now made by
            # it, once — never alongside it.
            self._plan_relations(
                selection=inline_node.select,
                parent_entity_def=target_entity_def,
                parent_step=inline_step,
                steps=steps,
            )

    def _plan_provider_relation(
        self,
        relation_name: str,
        relation_def: dict,
        relation_selection: NormalizedSelectionNode,
        parent_entity_def: dict,
        parent_step: PlanStep,
        target_entity_name: str,
        target_entity_def: dict,
        cardinality: str,
        steps: list[PlanStep],
    ) -> Optional[PlanStep]:
        """
        Plan a provider relation (two-hop through Relationship entity).

        Creates two steps:
        1. Relationship step: fetch relationships matching parent IDs
        2. Target step: fetch target entities using IDs from relationships

        Returns the final target step for recursive planning.
        """
        # Get provider config
        provider_name = relation_def.get("provider", "relations_db")
        provider = self.graph.get("relation_providers", {}).get(provider_name, {})

        # Provider field names
        subject_field = provider.get("subject_field", "subject_id")
        object_field = provider.get("object_field", "object_id")
        type_field = provider.get("type_field", "relationship_type")
        status_field = provider.get("status_field", "status")

        # Provider entity (Relationship)
        provider_entity_name = provider.get("entity", "Relationship")
        provider_entity_def = self.entities.get(provider_entity_name)
        provider_service = provider.get("service", "relations")

        if not provider_entity_def:
            # Fallback: create minimal entity def for Relationship
            provider_entity_def = {
                "service": provider_service,
                "keys": ["id"],
                "fields": {},
            }

        direction = relation_def.get("direction", "out")

        # Determine which fields to use based on direction
        # direction="in": parent.id matches subject_id, get object_id for target
        # direction="out": parent.id matches object_id, get subject_id for target
        if direction == "in":
            parent_match_field = subject_field  # e.g., "subject_id"
            target_id_field = object_field      # e.g., "object_id"
        else:
            parent_match_field = object_field   # e.g., "object_id"
            target_id_field = subject_field     # e.g., "subject_id"

        # Parent key field
        parent_keys = parent_entity_def.get("keys", ["id"])
        parent_key_field = parent_keys[0]

        # Build filters for Relationship step
        rel_filters: list[NormalizedFilter] = []

        # Add type filter
        rel_type = relation_def.get("type")
        if rel_type:
            rel_filters.append(
                NormalizedFilter(field=type_field, op="eq", value=rel_type)
            )

        # Add status filter
        status = relation_def.get("status")
        if status:
            rel_filters.append(
                NormalizedFilter(field=status_field, op="eq", value=status)
            )

        # Step 1: Fetch Relationship records
        # Fields needed: the target_id_field (to link to target entity)
        rel_step = PlanStep(
            id=self._next_step_id("Relationship"),
            entity=provider_entity_name,
            service=provider_service,
            filters=rel_filters,
            select_fields=[target_id_field, parent_match_field],
            order=[],
            limit=None,  # Get all matching relationships
            offset=0,
            depends_on=parent_step.id,
            parent_key_field=parent_key_field,
            child_match_field=parent_match_field,
            attach_as=None,  # Internal step, not attached directly
            cardinality="many",
            # ADR platform/015: the Relationship link row itself obeys the
            # default too — a deactivated link stops projecting its target,
            # which is exactly what deactivating a link means. Inherit the
            # caller's decision so `include_inactive` on the relation reaches
            # BOTH hops (otherwise the opt-out would half-apply).
            include_inactive=relation_selection.include_inactive,
        )
        steps.append(rel_step)

        # Step 2: Fetch target entities using IDs from Relationship
        target_keys = target_entity_def.get("keys", ["id"])
        target_key = target_keys[0]

        # Start with user-requested fields
        target_fields = list(relation_selection.fields)
        # Always include the key field
        if target_key not in target_fields:
            target_fields.append(target_key)

        target_step = PlanStep(
            id=self._next_step_id(target_entity_name),
            entity=target_entity_name,
            service=target_entity_def.get("service"),
            filters=list(relation_selection.filters),  # User filters on target
            select_fields=target_fields,
            order=relation_selection.order,
            limit=relation_selection.limit,
            offset=relation_selection.offset,
            depends_on=rel_step.id,
            parent_key_field=target_id_field,  # Get this field from Relationship (object_id or subject_id)
            child_match_field=target_key,       # Match against target's key (id)
            attach_as=relation_name,
            cardinality=cardinality,
            # Two-hop linking: attach to original parent, not to Relationship
            attach_to_step_id=parent_step.id,
            link_through_step_id=rel_step.id,
            link_field=parent_match_field,  # e.g., subject_id links Relationship back to Company
            include_inactive=relation_selection.include_inactive,  # ADR platform/015
        )
        steps.append(target_step)

        return target_step

    def _resolve_relation_mapping(
        self,
        relation_def: dict,
        parent_entity_def: dict,
        target_entity_def: dict,
        relation_selection: NormalizedSelectionNode,
    ) -> tuple[str, str, list[NormalizedFilter], list[str]]:
        """
        Resolve how to link parent results to child query.

        Returns:
            Tuple of (parent_key_field, child_match_field, extra_filters, child_required_fields)
            - parent_key_field: field to extract from parent items
            - child_match_field: field in child to match against parent key
            - extra_filters: additional filters to add (e.g., relationship_type)
            - child_required_fields: fields the child MUST include for further chaining
        """
        extra_filters: list[NormalizedFilter] = []
        child_required_fields: list[str] = []

        kind = relation_def.get("kind", "")

        # New format: kind=provider (through relation provider like relations_db)
        if kind == "provider":
            # Get provider config from graph
            provider_name = relation_def.get("provider", "relations_db")
            provider = self.graph.get("relation_providers", {}).get(provider_name, {})

            subject_field = provider.get("subject_field", "subject_id")
            object_field = provider.get("object_field", "object_id")
            type_field = provider.get("type_field", "relationship_type")
            status_field = provider.get("status_field", "status")

            direction = relation_def.get("direction", "out")

            # Parent key is typically "id"
            parent_keys = parent_entity_def.get("keys", ["id"])
            parent_key_field = parent_keys[0]

            # Determine match field based on direction
            # direction="out": parent.id -> relationship.object_id, get subject_id for target
            # direction="in": parent.id -> relationship.subject_id, get object_id for target
            if direction == "out":
                child_match_field = object_field
                target_key_field = subject_field
            else:  # direction == "in"
                child_match_field = subject_field
                target_key_field = object_field

            # Child needs target_key_field for further chaining
            child_required_fields.append(target_key_field)
            child_required_fields.append(child_match_field)

            # Add type filter if specified
            rel_type = relation_def.get("type")
            if rel_type:
                extra_filters.append(
                    NormalizedFilter(field=type_field, op="eq", value=rel_type)
                )

            # Add status filter if specified
            status = relation_def.get("status")
            if status:
                extra_filters.append(
                    NormalizedFilter(field=status_field, op="eq", value=status)
                )

            return parent_key_field, child_match_field, extra_filters, child_required_fields

        # New format: kind=ref (direct FK relation)
        if kind == "ref":
            ref = relation_def.get("ref", {})
            # Parent key is the from_field (e.g., subject_id in Relationship)
            parent_key_field = ref.get("from_field")
            # Child matches on to_field (e.g., id in Property)
            child_match_field = ref.get("to_field", "id")

            # Child needs to return the match field
            child_required_fields.append(child_match_field)

            return parent_key_field, child_match_field, extra_filters, child_required_fields

        # Fallback: relation without kind (should not happen after normalization)
        # Use standard id-based linking
        parent_keys = parent_entity_def.get("keys", ["id"])
        target_keys = target_entity_def.get("keys", ["id"])
        return parent_keys[0], target_keys[0], extra_filters, child_required_fields

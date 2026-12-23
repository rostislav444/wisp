"""
Pydantic models for JSON Query DSL.

These define the structure of incoming queries and normalized internal representations.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field


# --- Normalized types (internal representation after validation) ---

class NormalizedFilter(BaseModel):
    """
    Normalized filter representation.

    Input: {"name__icontains": "test"}
    Normalized: NormalizedFilter(field="name", op="icontains", value="test")
    """
    field: str
    op: str  # eq, in, icontains, gte, lte, isnull, contains, has
    value: Any


class NormalizedOrder(BaseModel):
    """
    Normalized order representation.

    Input: "-created_at"
    Normalized: NormalizedOrder(field="created_at", dir="desc")
    """
    field: str
    dir: Literal["asc", "desc"]


# --- Aggregation ---

class AggregateSpec(BaseModel):
    """
    One server-side aggregate column.

    Input JSON: {"fn": "sum", "field": "amount", "as": "revenue"}

    `fn`    — aggregate function (sum/count/avg/min/max).
    `field` — column to aggregate; optional only for `count` → COUNT(*).
    `label` — output alias for the value in the response row. Accepts the
              JSON key "as" (aliased) so the wire format reads naturally;
              falls back to "<fn>_<field>" (or "<fn>" for count(*)) when omitted.
    """
    model_config = ConfigDict(populate_by_name=True)

    fn: Literal["sum", "count", "avg", "min", "max"]
    field: Optional[str] = None
    label: Optional[str] = Field(default=None, alias="as")

    @property
    def output_key(self) -> str:
        """Resolved response-row key for this aggregate's value."""
        if self.label:
            return self.label
        if self.field:
            return f"{self.fn}_{self.field}"
        return self.fn


# --- Input types (from client) ---

class ExpandNode(BaseModel):
    """
    Expand node for belongsTo relations (FK -> parent entity).

    Used to load parent entities in a single batch query.
    Example: expand: {"make": ["id", "name"]} expands Vehicle.make_id -> VehicleMake
    """
    fields: list[str] = Field(default_factory=list)
    # ADR platform/015: an expanded parent obeys the same live-rows default as
    # a root selection (a deactivated VehicleMake is "not found" and the row
    # simply carries no `make`). Long form `{"fields": [...],
    # "include_inactive": true}` opts this one expand out.
    include_inactive: bool = False


class SelectionNode(BaseModel):
    """
    Selection node for query - defines what to fetch at each level.

    Supports nested relations with their own filters/order/pagination.
    Also supports expand for belongsTo (parent) relations.
    """
    fields: list[str] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)  # raw: {"name__icontains": "test"}
    order: list[str] = Field(default_factory=list)  # raw: ["-created_at", "name"]
    limit: Optional[int] = None
    offset: int = 0
    relations: dict[str, SelectionNode] = Field(default_factory=dict)
    # Expand belongsTo relations: {"make": ["id", "name"]} or {"make": {"fields": ["id", "name"]}}
    expand: dict[str, Union[list[str], ExpandNode]] = Field(default_factory=dict)
    # Inline hasMany FK relations: {"property": {"fields": [...], "filters": {...}, "limit": 50}}
    inline: dict[str, "SelectionNode"] = Field(default_factory=dict)
    # Server-side aggregation (root entity only): collapse rows into aggregates.
    # Empty → ordinary row fetch (back-compat). See AggregateSpec.
    aggregate: list[AggregateSpec] = Field(default_factory=list)
    group_by: list[str] = Field(default_factory=list)
    # ADR platform/015 — visibility switch, NOT a filter. The platform adds
    # `is_active IS NOT FALSE` to every selection over a model that has the
    # column; `include_inactive: true` turns that default off for THIS node
    # (archive screens, restore, audit). Sits next to limit/ordering because it
    # describes the SLICE, not a predicate on a column: writing it as a filter
    # would collide with rule 2 ("explicit `is_active` in filters wins").
    include_inactive: bool = False


class JSONQuery(BaseModel):
    """
    Main query structure from client.

    Example:
    {
        "action": "query",
        "entity": "Person",
        "filters": {"id__eq": 145},
        "select": {
            "fields": ["id", "first_name"],
            "relations": {
                "owned_properties": {...}
            }
        }
    }
    """
    action: Literal["query"]  # MVP: only query supported
    entity: str
    filters: dict[str, Any] = Field(default_factory=dict)  # root filters
    select: SelectionNode = Field(default_factory=SelectionNode)


# --- Normalized query (after validation) ---

class NormalizedExpandNode(BaseModel):
    """Normalized expand node for belongsTo relations."""
    fields: list[str]
    fk_field: str  # The FK field in parent entity (e.g., "make_id")
    target_entity: str  # The target entity name (e.g., "VehicleMake")
    # Column in the TARGET the FK points at. Almost always the target's own
    # "id", but a declared cross-service ref (`kind="ref"`, `cardinality="one"`)
    # may point at any column via `ref.to_field` — the `relations` spelling of
    # the same edge has always honoured it (`planner._resolve_relation_mapping`,
    # `ref.get("to_field", "id")`). Carrying it here keeps `expand` and
    # `relations` on ONE rule instead of hardcoding "id" in the planner, which
    # would have silently assembled the wrong rows the first time a ref
    # declared `to_field` != "id".
    to_field: str = "id"
    include_inactive: bool = False  # ADR platform/015 — see ExpandNode


class NormalizedInlineNode(BaseModel):
    """Normalized inline node for hasMany FK relations (parent <- FK)."""
    target_entity: str  # Target entity name (e.g., "Property")
    fk_field: str  # FK field in target entity pointing to parent (e.g., "parent_id")
    select: "NormalizedSelectionNode"  # Full sub-query for the inline relation


class NormalizedSelectionNode(BaseModel):
    """Selection node with normalized filters and order."""
    fields: list[str]
    filters: list[NormalizedFilter]
    order: list[NormalizedOrder]
    limit: Optional[int]
    offset: int
    relations: dict[str, NormalizedSelectionNode]
    expand: dict[str, NormalizedExpandNode] = Field(default_factory=dict)
    inline: dict[str, NormalizedInlineNode] = Field(default_factory=dict)
    aggregate: list[AggregateSpec] = Field(default_factory=list)
    group_by: list[str] = Field(default_factory=list)
    # ADR platform/015: True when this node opted out of the default
    # live-rows-only visibility — either explicitly (`include_inactive: true`)
    # or implicitly (the node's own filters mention `is_active`, so "explicit
    # beats implicit" applies). See `QueryValidator._normalize_selection`.
    include_inactive: bool = False


class NormalizedQuery(BaseModel):
    """Query with all filters/order normalized."""
    action: Literal["query"]
    entity: str
    filters: list[NormalizedFilter]
    select: NormalizedSelectionNode
    # 🪤 There used to be an `is_single` flag here, set when the root filters
    # contained `id__eq`, which made the assembler return a BARE object instead
    # of the list envelope. ADR platform/014 deleted it outright: the SHAPE of
    # the response must not depend on the VALUE of a filter. Every entity query
    # now returns `{"data": {"items": [...], "pagination": {...}}}`; "one record,
    # not a list" is the caller's job (`queryOne` = `items[0]`).


# --- Service request/response types ---

class InternalQueryRequest(BaseModel):
    """
    Request format for internal service calls.

    POST /internal/query
    """
    entity: Optional[str] = None  # Entity name (optional for backwards compatibility)
    filters: list[NormalizedFilter]
    fields: list[str]
    order: list[NormalizedOrder] = Field(default_factory=list)
    limit: Optional[int] = None
    offset: int = 0
    # Aggregation (back-compat: empty → ordinary row fetch, unchanged behaviour).
    # When non-empty, the service returns aggregate rows in `items` instead of
    # model rows: one row per group (with group_by columns + aggregate aliases),
    # or a single summary row when group_by is empty.
    aggregate: list[AggregateSpec] = Field(default_factory=list)
    group_by: list[str] = Field(default_factory=list)
    # ADR platform/015 — the visibility default is enforced at the LAST layer
    # (`InternalRouter._apply_filters`), so it covers every caller of this
    # endpoint: the gateway, another service's internal call, and monolith's
    # in-process backend alike. A service that genuinely needs dead rows
    # (restore, dedup, audit) sets this to True; the default `False` means
    # "live rows only".
    include_inactive: bool = False


class InternalQueryResponse(BaseModel):
    """
    Response format from internal service calls.

    Always returns items + total for pagination.
    """
    items: list[dict[str, Any]]
    total: int
    limit: Optional[int] = None
    offset: int = 0


class PaginationInfo(BaseModel):
    """Pagination metadata in response."""
    total: int
    limit: Optional[int]
    offset: int
    has_next: bool


# --- Mutation types ---

class InternalMutationRequest(BaseModel):
    """
    Request format for internal service mutations.

    POST /internal/create
    POST /internal/update
    POST /internal/rewrite
    DELETE /internal/delete
    POST /internal/get_or_create
    """
    entity: str  # Entity name (e.g., "Person", "Contact")
    operation: Literal["create", "update", "rewrite", "delete", "get_or_create"]
    data: dict[str, Any] = Field(default_factory=dict)
    filters: list[NormalizedFilter] = Field(default_factory=list)  # For update/rewrite/delete
    response: Optional[List[str]] = None  # Fields to return


class InternalMutationResponse(BaseModel):
    """
    Response format from internal service mutations.

    For create: returns created item
    For update/rewrite: returns updated items
    For delete: returns deleted count
    """
    items: list[dict[str, Any]] = Field(default_factory=list)
    count: int = 0  # Number of affected rows


class MutationResult(BaseModel):
    """Result of a single mutation operation."""
    entity: str
    operation: Literal["create", "update", "rewrite", "delete", "get_or_create"]
    success: bool
    data: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = None
    error: Optional[str] = None
    count: int = 0


class TransactionResult(BaseModel):
    """Result of a transaction execution."""
    success: bool
    results: list[MutationResult] = Field(default_factory=list)
    variables: dict[str, Any] = Field(default_factory=dict)  # Resolved $refs
    rolled_back: bool = False
    error: Optional[str] = None

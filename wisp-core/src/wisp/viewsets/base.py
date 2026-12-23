"""
ViewSet base classes for Supergraph - DRF-style configuration.

Models stay pure ORM. All graph configuration lives here.

Usage:
    class PersonViewSet(ModelViewSet):
        model = Person
        # service auto-inferred: "person"

    class RelationshipViewSet(RelationsViewSet):
        model = Relationship
        service = "relations"  # override default

        attach = [
            # Add "ownedProperties" field to Person entity
            AttachRelation(
                parent_entity="Person",
                name="ownedProperties",
                target_entity="Property",
                relationship_type="property_owner",
            ),
        ]
"""

from __future__ import annotations


from dataclasses import dataclass, field
from typing import Any, Literal, Optional, List, TYPE_CHECKING

from sqlalchemy import inspect
from sqlalchemy.orm import DeclarativeBase

if TYPE_CHECKING:  # pragma: no cover
    from ..messaging.events import EventConfig


# =============================================================================
# Configuration dataclasses
# =============================================================================


@dataclass
class Through:
    """Through relation configuration (for many-to-many via junction table)."""
    parent_key: str = "id"
    child_match_field: str = ""  # Field in child that matches parent key
    target_key_field: str = ""   # Field to extract for next hop
    static_filters: dict[str, Any] = field(default_factory=dict)  # e.g. {"relationship_type": "owner"}


@dataclass
class Ref:
    """Direct reference configuration (FK relation)."""
    from_field: str = ""
    to_field: str = "id"


def _snake_case(name: str) -> str:
    """CamelCase entity name → snake_case (WarehouseItem → warehouse_item)."""
    import re
    s = re.sub(r"(?<!^)(?=[A-Z])", "_", name)
    return s.lower()


def _camel_lower(name: str) -> str:
    """Entity name → lower-camelCase relation name (Item → item,
    CatalogueItem → catalogueItem)."""
    return name[:1].lower() + name[1:] if name else name


@dataclass
class PolyRef:
    """Polymorphic cross-service FK: a `<name>_id` + `<name>_type` pair where
    the TYPE column holds the target entity NAME, so different rows point at
    different entities (Contract.object_id + object_type ∈ Property/Vehicle/
    Person). Declared on the model:

        class Contract(BaseModel):
            __poly_refs__ = [PolyRef(name="object", targets=["Property","Vehicle","Person"])]

    The resolver reads `object_type` per row → picks the matching entity →
    fetches by `object_id`, ALL in one JsonQL query (no client-side multi-fetch).

    - `name`      → relation name in the response (also default field prefix)
    - `id_field`  → id column (default `<name>_id`)
    - `type_field`→ discriminator column (default `<name>_type`)
    - `targets`   → allowed entity names; type value must be one of these
    - `to_field`  → column on the target to match (default `id`)
    """
    name: str
    targets: list[str] = field(default_factory=list)
    id_field: str = ""
    type_field: str = ""
    to_field: str = "id"

    def resolved_id_field(self) -> str:
        return self.id_field or f"{self.name}_id"

    def resolved_type_field(self) -> str:
        return self.type_field or f"{self.name}_type"


@dataclass
class CrossRef:
    """Cross-service FK declared ON THE MODEL (Django select_related-style).

    Lives next to the entity instead of the central relations registry. The
    target is a STRING entity name (not an imported class) so the owning
    service never imports the foreign model — the link stays logical, resolved
    by the graph (and in monolith via the shared DB).

    Naming convention (enforced): the FK column MUST be `snake(target)+"_id"`.
    So `CrossRef(target="Item")` expects column `item_id`;
    `CrossRef(target="CatalogueItem")` expects `catalogue_item_id`. If the
    column deviates, the compiler raises — rename the column + migrate
    (per project convention), don't special-case here.

    The relation NAME defaults to lower-camelCase of target (Item → `item`,
    CatalogueItem → `catalogueItem`); override with `name` if two refs point
    at the same target.

    Usage on a SQLAlchemy model:
        class WarehouseItem(BaseModel):
            __cross_refs__ = [CrossRef(target="Item", field="catalogue_item_id")]

    `field` is optional — if omitted it's derived as snake(target)+"_id".
    Provide it explicitly when the column name legitimately differs from the
    target's snake form (kept as an escape hatch, but the compiler still
    warns).
    """
    target: str                                     # entity name (string)
    field: str = ""                                 # FK column; default snake(target)+_id
    name: str = ""                                  # relation name; default camelLower(target)
    cardinality: Literal["one", "many"] = "one"     # FK ref is one by default
    to_field: str = "id"

    def resolved_field(self) -> str:
        return self.field or f"{_snake_case(self.target)}_id"

    def resolved_name(self) -> str:
        return self.name or _camel_lower(self.target)


@dataclass
class AttachRelation:
    """
    Attach a relation to a foreign entity.

    Used by RelationsViewSet to inject relations into other entities
    without modifying their viewsets.

    Two modes:
    1. Simplified (via relationship_type): auto-resolves through relations service
    2. Explicit (via through/ref): manual configuration for complex cases

    Example (simplified):
        AttachRelation(
            parent_entity="Person",        # Add field to Person
            name="ownedProperties",        # Relation name
            target_entity="Property",      # Returns Property objects
            relationship_type="property_owner",  # How to find relation
        )

    Example (explicit ref):
        AttachRelation(
            parent_entity="Relationship",
            name="property",
            target_entity="Property",
            ref=Ref(from_field="subject_id", to_field="id"),
            cardinality="one",
        )
    """
    parent_entity: str          # Entity to attach field to (e.g. "Person")
    name: str                   # Relation name on parent (e.g. "ownedProperties")
    target_entity: str          # Target entity type (e.g. "Property")
    relationship_type: str = "" # Relationship type in DB (optional for ref relations)

    # Optional overrides (with sensible defaults)
    parent_id_field: str = "id"
    target_id_field: str = "id"
    filters: dict[str, Any] = field(default_factory=lambda: {"status": "active"})
    cardinality: Literal["one", "many"] = "many"
    # Direction for provider relations:
    # "in" = parent is subject (parent.id matches subject_id, get object_id for target)
    # "out" = parent is object (parent.id matches object_id, get subject_id for target)
    direction: Literal["in", "out"] = "out"

    # Explicit relation configuration (use instead of relationship_type for complex cases)
    through: Through | None = None
    ref: Ref | None = None


@dataclass
class RelationConfig:
    """Relation configuration for direct declaration in viewsets."""
    target: str
    cardinality: Literal["one", "many"] = "many"
    through: Through | None = None
    ref: Ref | None = None


@dataclass
class AccessConfig:
    """Access control configuration."""
    tenant_strategy: Literal["none", "direct", "via_relations", "composite"] = "none"
    tenant_field: Optional[str] = None
    # For POLYMORPHIC carriers (e.g. Invoice with subject_type/subject_id): the
    # scope must also pin the discriminator (subject_type IN type_values) so a row
    # whose id collides across types (a person id == a property id) can't leak.
    type_field: Optional[str] = None
    type_values: Optional[list] = None
    # For "composite": ordered list of strategies — FIRST applicable for the
    # principal wins (admin → direct(company_id); building-manager → via_relations).
    strategies: Optional[list] = None

    @classmethod
    def none(cls) -> "AccessConfig":
        return cls(tenant_strategy="none")

    @classmethod
    def direct(cls, tenant_field: str) -> "AccessConfig":
        return cls(tenant_strategy="direct", tenant_field=tenant_field)

    @classmethod
    def via_relations(cls, tenant_field: str, type_field: Optional[str] = None,
                      type_values: Optional[list] = None) -> "AccessConfig":
        return cls(tenant_strategy="via_relations", tenant_field=tenant_field,
                   type_field=type_field, type_values=type_values)

    @classmethod
    def composite(cls, *configs: "AccessConfig") -> "AccessConfig":
        """Try each strategy in order; the first that resolves a scope for the
        principal wins (e.g. company-admin scoped by company_id; building-manager,
        who has no company_id, scoped by managed property). No regression: admin's
        company_id scope covers ALL subjects, not just property ones."""
        return cls(tenant_strategy="composite", strategies=list(configs))

    def as_dict(self) -> dict:
        return {
            "tenant_strategy": self.tenant_strategy,
            "tenant_field": self.tenant_field,
            "type_field": self.type_field,
            "type_values": self.type_values,
            "strategies": [s.as_dict() for s in self.strategies] if self.strategies else None,
        }


# =============================================================================
# Auto-discovery helpers
# =============================================================================

# Default filters by column type.
#
# `or_null` (ADR platform/014) rides alongside `eq`/`isnull` on every scalar
# type: `field__or_null: value` → `field = value OR field IS NULL`. It is the
# tenancy slice — system rows (`company_id IS NULL`) plus one company's own
# rows — as ONE ordered, paginated result. Not offered for `json`, where `eq`
# on a document is already a blunt instrument.
DEFAULT_FILTERS_BY_TYPE = {
    "int": ["eq", "in", "gte", "lte", "isnull", "or_null"],
    "string": ["eq", "in", "icontains", "isnull", "or_null"],
    "bool": ["eq", "isnull", "or_null"],
    "float": ["eq", "in", "gte", "lte", "isnull", "or_null"],
    "datetime": ["eq", "gte", "lte", "isnull", "or_null"],
    "date": ["eq", "gte", "lte", "isnull", "or_null"],
    "json": ["eq", "isnull", "contains", "has"],
}

# Types that are sortable by default
DEFAULT_SORTABLE_TYPES = {"int", "string", "float", "datetime", "date", "bool"}


def get_column_type(column) -> tuple[str, list[str] | None]:
    """
    Map SQLAlchemy column type to simple type string.

    Returns:
        Tuple of (type_name, enum_values or None)
    """
    type_name = column.type.__class__.__name__.lower()

    if type_name in ("integer", "biginteger", "smallinteger"):
        return "int", None
    elif type_name in ("string", "text", "varchar"):
        return "string", None
    elif type_name in ("boolean",):
        return "bool", None
    elif type_name in ("float", "numeric", "decimal"):
        return "float", None
    elif type_name in ("datetime", "timestamp"):
        return "datetime", None
    elif type_name in ("date",):
        return "date", None
    elif type_name in ("json", "jsonb"):
        return "json", None
    elif type_name == "enum":
        # Extract enum values from SQLAlchemy Enum type
        enum_values = None
        if hasattr(column.type, 'enum_class') and column.type.enum_class is not None:
            # Python Enum class
            enum_values = [e.value for e in column.type.enum_class]
        elif hasattr(column.type, 'enums'):
            # String-based enum
            enum_values = list(column.type.enums)
        return "enum", enum_values
    else:
        return "string", None


# `table_name_to_entity_name()` — the table-name-to-entity-name GUESSING
# helper named in the `core/fk_resolution.py` incident docstring — used to
# live here. Deleted outright (2026-08): a repo-wide grep confirmed zero
# callers anywhere in this codebase (its only two prior call sites,
# `introspect_model_fields` below and `QueryValidator._find_expand_target_
# entity`, were already migrated to the deterministic `resolve_fk_targets()`
# lookup — see that module for the incident this replaced). Left in place it
# was a loaded gun: a function named exactly after a fixed data-corruption
# bug, implementing exactly that bug's mechanism, one import away from being
# wired back in by a future "helpful" caller. Do not resurrect it — if a
# table name ever needs to become an entity name again, that decision
# belongs to `resolve_fk_targets()`, matched against the real cross-service
# entity/table graph, never a standalone string transform.


def introspect_model_fields(
    model: type[DeclarativeBase],
    fields_include: Optional[List[str]] = None,
    fields_exclude: Optional[List[str]] = None,
    filter_overrides: dict[str, list[str]] | None = None,
    sortable_fields: set[str] | None = None,
) -> dict[str, dict]:
    """
    Auto-discover fields from SQLAlchemy model.

    Returns dict of field definitions ready for GraphJSON.
    Includes foreign key information when present.
    """
    fields_exclude = fields_exclude or []
    filter_overrides = filter_overrides or {}
    mapper = inspect(model)

    result = {}

    for column in mapper.columns:
        field_name = column.key

        # Skip excluded fields
        if field_name in fields_exclude:
            continue

        # If include list specified, only include those
        if fields_include is not None and field_name not in fields_include:
            continue

        # Determine type and enum values
        field_type, enum_values = get_column_type(column)

        # Determine filters
        if field_name in filter_overrides:
            filters = filter_overrides[field_name]
        else:
            # For enums, use string-like filters
            filter_type = "string" if field_type == "enum" else field_type
            filters = DEFAULT_FILTERS_BY_TYPE.get(filter_type, ["eq", "in"])

        # Determine sortable
        if sortable_fields is not None:
            sortable = field_name in sortable_fields
        else:
            # By default, scalar types except json are sortable (enums too)
            sortable = field_type in DEFAULT_SORTABLE_TYPES or field_type == "enum"

        # Determine nullable (primary keys are never nullable for our purposes)
        is_primary_key = column.primary_key
        nullable = column.nullable if not is_primary_key else True  # id is always auto-generated

        field_def = {
            "type": field_type,
            "filters": filters,
            "sortable": sortable,
            "nullable": nullable,
        }

        # Add enum values if present
        if enum_values is not None:
            field_def["enum_values"] = enum_values

        # Check for foreign key and record its target TABLE — the one fact
        # SQLAlchemy gives us that is never a guess. Do NOT derive
        # `target_entity` here: at this point we only know one model in
        # isolation, not the full cross-service graph, so there is no way
        # to know (a) which registered entity actually backs that table, or
        # (b) whether more than one does. Naming a guessed entity here is
        # exactly the bug this shape replaced (see `core/fk_resolution.py`
        # module docstring for the full incident) — `wherehouse_items`
        # would PascalCase to "WherehouseItem", which is not the registered
        # entity name (`WarehouseItem`, via an explicit `get_entity_name()`
        # override), and a downstream fallback used to paper over that by
        # matching on the expand key's bare name instead — landing on
        # `catalogue.Item` for a `wherehouse` FK because both happen to
        # register an entity whose name contains "Item". `target_entity` is
        # filled in exactly once, deterministically, by
        # `resolve_fk_targets()` after all services' schemas are merged and
        # every entity's own `table` (see `ModelViewSet.get_table_name`) is
        # known — matching this `target_table` against that map is the only
        # place a target entity is ever decided.
        if column.foreign_keys:
            for fk in column.foreign_keys:
                target_table = fk.column.table.name
                target_column = fk.column.name

                field_def["fk"] = {
                    "target_table": target_table,
                    "target_field": target_column,
                }
                break  # Only take the first FK if multiple (rare case)

        result[field_name] = field_def

    return result


def get_model_keys(model: type[DeclarativeBase]) -> list[str]:
    """Get primary key field names from model."""
    mapper = inspect(model)
    return [pk.name for pk in mapper.primary_key]


# =============================================================================
# Mutation guard registry (ADR pending: supergraph/mutation-guard)
# =============================================================================
#
# Why this exists: the supergraph mutation dispatcher (`InternalRouter` in
# `service/internal_api.py`, called directly — same process, no HTTP — by
# `service/monolith_backend.py::mutate()` when `SUPERGRAPH_MODE=monolith`)
# compiles create/update/rewrite/delete into SQLAlchemy Core bulk statements.
# No ORM instance is ever loaded on that path, so a model's `before_update`/
# `before_delete` mapper events (e.g. `wherehouse/models/immutability.py`)
# NEVER fire — verified empirically. A `ModelViewSet` had no way to declare
# "this entity (or these fields, or these states) may not be written via the
# mutation API" that the dispatcher would actually consult. This registry +
# the attributes/hook below on `ModelViewSet` are that extension point.
#
# Populated automatically by `ModelViewSet.__init_subclass__` — a service
# just defines its viewsets as usual (`class FooViewSet(ModelViewSet): model
# = Foo`); nothing to opt into for the registration itself. Keyed by entity
# NAME (not the model class) because that's the key both dispatchers already
# use (`InternalRouter.entity_name`, `monolith_backend._ENTITY_MAP`), and
# because `get_entity_name()` can be overridden to differ from
# `model.__name__` (e.g. wherehouse's `WarehouseUnitOfMeasureViewSet`) —
# entity names are already required to be globally unique across every
# service for the gateway's flat schema, so this key is safe.
_ENTITY_VIEWSET_REGISTRY: dict[str, type["ModelViewSet"]] = {}

# Companion registry keyed by the SQLAlchemy model CLASS rather than entity
# name — needed by `Workflow.update_where` (`workflows/base.py`), which is
# handed the model class directly and has no entity-name string to look up
# with. Populated in lockstep with `_ENTITY_VIEWSET_REGISTRY`, same
# `__init_subclass__` hook, below.
_MODEL_VIEWSET_REGISTRY: dict[type, type["ModelViewSet"]] = {}


def get_viewset_for_entity(entity_name: str) -> Optional[type["ModelViewSet"]]:
    """Look up the `ModelViewSet` subclass that declared `entity_name`, if
    any. Returns None for entities with no registered ViewSet (e.g. ad-hoc
    SQLAlchemy models used directly in framework tests) — callers must
    treat that as "no guard declared", i.e. allow, to keep today's behavior
    for everything that isn't a real service ViewSet.
    """
    return _ENTITY_VIEWSET_REGISTRY.get(entity_name)


def is_workflow_update_forbidden(model: type) -> bool:
    """True iff `model`'s ViewSet declared `workflow_update_forbidden = True`
    — the narrow "not even trusted workflow code writes this" class (see
    the attribute's docstring on `ModelViewSet` for why this is a SEPARATE
    declaration from `mutable_operations`). Consulted by `Workflow.
    update_where` only; the gateway-path guard functions above never read
    this flag, and this function never reads `mutable_operations`/
    `protected_fields`. False (allow) for any model with no registered
    ViewSet, or whose ViewSet doesn't set this — i.e. every entity today
    except the ones that explicitly opt in.
    """
    viewset_cls = _MODEL_VIEWSET_REGISTRY.get(model)
    return bool(viewset_cls is not None and viewset_cls.workflow_update_forbidden)


def apply_declarative_mutation_guard(entity_name: str, operation: str, data: dict) -> None:
    """Stateless half of the mutation guard — no DB access, safe to call
    from both async dispatchers (`InternalRouter`) and the sync self-call
    bridge (`monolith_backend.mutate_sync`, which cannot run the async
    `check_mutation` hook — see that function's docstring for why). No-op
    (allows) when the entity has no registered ViewSet, or when its ViewSet
    declares no restriction — the default for every ViewSet that doesn't
    opt in, i.e. zero behavior change for the ~340 existing bare
    `ModelViewSet` subclasses already in this repo.

    Raises `fastapi.HTTPException(403, ...)` to reject, matching the
    convention already used elsewhere in this framework
    (`InternalRouter._resolve_column`, and the wherehouse guard this
    replaces) so a rejection surfaces as a clean 403 for direct/distributed
    HTTP callers and as `MutationResult(success=False, error=...)` for the
    monolith in-process path (`MutationExecutor.execute` catches any
    exception from `monolith_backend.mutate()` generically).
    """
    viewset_cls = _ENTITY_VIEWSET_REGISTRY.get(entity_name)
    if viewset_cls is None:
        return

    if operation not in viewset_cls.mutable_operations:
        from fastapi import HTTPException

        if not viewset_cls.mutable_operations:
            reason = "this entity is read-only via the mutation API"
        else:
            reason = (
                f"'{operation}' is not permitted — allowed operations: "
                f"{sorted(viewset_cls.mutable_operations)}"
            )
        hint = f" {viewset_cls.mutable_operations_hint}" if viewset_cls.mutable_operations_hint else ""
        raise HTTPException(status_code=403, detail=f"{entity_name}: {reason}.{hint}")

    if operation in ("update", "rewrite") and viewset_cls.protected_fields:
        locked = [f for f in (data or {}) if f in viewset_cls.protected_fields]
        if locked:
            from fastapi import HTTPException

            hints = "; ".join(
                viewset_cls.protected_fields[f] for f in locked if viewset_cls.protected_fields[f]
            )
            detail = f"{entity_name}: field(s) {sorted(locked)} cannot be written via {operation}."
            if hints:
                detail += f" {hints}"
            raise HTTPException(status_code=403, detail=detail)


# =============================================================================
# ViewSet base classes
# =============================================================================


class ModelViewSet:
    """
    Base viewset for entity models.

    Provides auto-discovery of fields from SQLAlchemy model.
    Override attributes to customize behavior.

    Example:
        class PersonViewSet(ModelViewSet):
            model = Person
            # service is auto-inferred from model name
            # service = "person"  (optional override)

            # Optional overrides
            fields_exclude = ["internal_note"]
            filter_overrides = {"name": ["eq", "icontains"]}
    """

    # Required
    model: type[DeclarativeBase]

    # Optional - auto-inferred from model name if not specified
    service: Optional[str] = None

    # Optional field configuration
    fields_include: Optional[List[str]] = None  # None = all fields
    fields_exclude: list[str] = []
    filter_overrides: dict[str, list[str]] = {}
    sortable_fields: set[str] | None = None  # None = auto by type

    # Pagination defaults
    pagination_default_limit: int = 50
    pagination_max_limit: int = 200

    # Relations declared directly on this entity
    relations: dict[str, RelationConfig] = {}

    # Access control (set at module level below to avoid mutable default)
    access: AccessConfig

    # Cache configuration
    cache: Optional["CacheConfig"] = None

    # Event publishing (ADR inventory/004 A2 wave-1-nomenclature): when set,
    # InternalRouter publishes a Redis event after a successful
    # create/update/rewrite/delete commit, for the operations declared in
    # `events.publish`. None (default) = no events, zero behavior change for
    # every existing ViewSet.
    events: Optional["EventConfig"] = None

    # ── Mutation guard (declarative + hook) ─────────────────────────────
    # Read by the mutation dispatcher (`InternalRouter._handle_create/
    # _handle_update/_handle_rewrite/_handle_delete` in `service/
    # internal_api.py`) BEFORE talking to the database — the one place
    # common to distributed mode, direct HTTP calls to a service, AND
    # monolith mode (`monolith_backend.mutate()` calls those same methods
    # in-process). See the "Mutation guard registry" banner above this
    # class for why a framework-level extension point was needed at all.
    #
    # Defaults = fully open (every operation allowed, no protected fields,
    # no-op hook) — BYTE-FOR-BYTE today's behavior. Every one of the ~340
    # existing bare `ModelViewSet` subclasses in this repo is unaffected
    # until it explicitly sets one of these on itself.
    #
    # Two complementary layers, because one shape doesn't fit the two real
    # cases this was built for (wherehouse WS2/inventory-004):
    #   1. `mutable_operations` / `protected_fields` — declarative, no DB
    #      access, checked unconditionally (also cheaply reusable from the
    #      sync self-call bridge, `monolith_backend.mutate_sync`, via
    #      `apply_declarative_mutation_guard`). Answers "which verbs / which
    #      fields are NEVER allowed for this entity", independent of any
    #      row's state — e.g. an append-only ledger entity (no verb, ever),
    #      or a field that must only change via a workflow (no bare write,
    #      ever, regardless of the row's current value).
    #   2. `check_mutation()` — a hook, because "is this legal" sometimes
    #      depends on the ROW being written (e.g. "this document is only
    #      editable while it's still a draft" — a fact only the database
    #      knows, not expressible as a static set of verbs/fields). Override
    #      it to load whatever state you need via `session`/`router` and
    #      raise `fastapi.HTTPException(403, ...)` to reject. Called AFTER
    #      the declarative checks above pass. Default: allow (no-op).
    mutable_operations: frozenset[str] = frozenset({"create", "update", "rewrite", "delete"})
    mutable_operations_hint: str = ""  # extra guidance appended to a full-deny message
    protected_fields: dict[str, str] = {}  # field name -> hint on the legitimate way to change it

    # ── Workflow-path guard — DELIBERATELY SEPARATE from the three
    # attributes above. `mutable_operations`/`protected_fields`/
    # `check_mutation` gate the UNTRUSTED gateway/CRUD path only
    # (`InternalRouter`, consulted via `apply_declarative_mutation_guard`).
    # Trusted, in-process workflow code (`supergraph.workflows.base.
    # Workflow`) is EXPECTED to bypass those — that is the entire reason a
    # `lot_set_status` workflow may write `Lot.status`, or `post_document`
    # may write a `StockDocument` past "draft": those declarative rules
    # exist because the CALLER (an arbitrary gateway client) isn't trusted
    # to decide when a status transition is legitimate, not because the
    # FIELD itself may never change. Reusing `mutable_operations` for the
    # workflow path would break every one of those legitimate writers.
    #
    # A narrower, genuinely different class of entity exists: an
    # append-only ledger or its read-only projection, where "no direct
    # write" is a DOMAIN INVARIANT independent of who's asking — not even
    # trusted workflow code should bulk-UPDATE it via `Workflow.
    # update_where()` (a Core-level bulk statement with the exact same
    # "never loads an ORM instance" shape as the gateway path this whole
    # mechanism was built for). The only legitimate writer for such an
    # entity is specific in-process ORM code that knows the domain rule
    # (e.g. `StockService._update_balance`), never a generic bulk update.
    # `workflow_update_forbidden` is that declaration, consulted ONLY by
    # `Workflow.update_where` (via `is_workflow_update_forbidden` below) —
    # independent of `mutable_operations`, an entity may set either, both,
    # or neither.
    #
    # Default False: zero behavior change for every existing `update_where`
    # call in the repo today (period_closing, cancel_reservation,
    # update_reservation_status, payroll_calculation, tax_report_poll,
    # tax_report_submit — none of them touch an entity that would set this).
    workflow_update_forbidden: bool = False

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        # Abstract/intermediate viewsets (e.g. `RelationsViewSet` itself,
        # before a service subclasses it with a real `model`) have nothing
        # to register — `model` is a bare annotation on `ModelViewSet`, not
        # a real attribute, so `getattr` cleanly returns None for them.
        model = getattr(cls, "model", None)
        if model is None:
            return
        # Keyed by the model CLASS — `Workflow.update_where(session, model,
        # ...)` receives the SQLAlchemy class directly, never an entity-name
        # string, so it needs its own lookup independent of
        # `_ENTITY_VIEWSET_REGISTRY` (which is keyed by `get_entity_name()`,
        # possibly overridden away from `model.__name__`).
        _MODEL_VIEWSET_REGISTRY[model] = cls
        try:
            entity_name = cls.get_entity_name()
        except Exception:  # noqa: BLE001 — never let registration break an import
            return
        _ENTITY_VIEWSET_REGISTRY[entity_name] = cls

    @classmethod
    async def check_mutation(cls, operation: str, request: Any, session: Any, router: Any) -> None:
        """Stateful mutation guard hook — override for row-state-dependent
        decisions the declarative attributes above can't express (e.g. "this
        document is locked once posted, but editable while draft").

        Called by `InternalRouter` for every create/update/rewrite/delete,
        after the declarative checks pass, before the write executes.

        Args:
            operation: "create" | "update" | "rewrite" | "delete"
            request: the `InternalMutationRequest` being executed (`.data`,
                `.filters`, `.entity`).
            session: the `AsyncSession` the calling dispatcher is using —
                query it for current row state if the decision depends on it,
                e.g. `stmt = router._apply_filters(select(router.model),
                request.filters, include_inactive=True); rows = (await
                session.execute(stmt)).scalars().all()`.
                🪤 Pass `include_inactive=True` in a guard: it must see EVERY
                row the write would touch (ADR platform/015 makes the default
                live-rows-only, and a guard that can't see an archived row
                would wave through a mutation on it).
            router: the calling `InternalRouter` instance — gives access to
                `router.model` (the SQLAlchemy model) and its filter/coercion
                helpers, so a hook doesn't have to reimplement filter
                translation to find the rows an operation would touch.

        Raise `fastapi.HTTPException(403, detail=...)` (or any exception) to
        reject; return normally (None) to allow. Default: allow.

        Not invoked from `monolith_backend.mutate_sync` (the sync self-call
        bridge for service code calling its own gateway synchronously from
        inside a workflow greenlet) — that path only runs the declarative
        checks above. See that function's docstring.
        """
        return None

    @classmethod
    def get_entity_name(cls) -> str:
        """Get entity name (model class name)."""
        return cls.model.__name__

    @classmethod
    def get_table_name(cls) -> str:
        """Physical table name backing this entity — the ground truth that
        `resolve_fk_targets()` (`core/fk_resolution.py`) matches an FK's
        `target_table` against to find its target entity DETERMINISTICALLY,
        instead of guessing a name from the table (see that module for why
        the guess was unsafe). Uses `inspect(model).local_table` rather than
        a bare `model.__tablename__` attribute so this keeps working if a
        model ever uses joined-table inheritance, where `__tablename__` may
        only be declared on a base class."""
        return inspect(cls.model).local_table.name

    @classmethod
    def get_service(cls) -> str:
        """Get service name. Auto-inferred from model name if not specified."""
        if cls.service is not None:
            return cls.service
        return cls.model.__name__.lower()

    @classmethod
    def get_fields(cls) -> dict[str, dict]:
        """Get field definitions with auto-discovery."""
        return introspect_model_fields(
            cls.model,
            fields_include=cls.fields_include,
            fields_exclude=cls.fields_exclude,
            filter_overrides=cls.filter_overrides,
            sortable_fields=cls.sortable_fields,
        )

    @classmethod
    def get_keys(cls) -> list[str]:
        """Get primary key fields."""
        return get_model_keys(cls.model)

    @classmethod
    def get_relations(cls) -> dict[str, dict]:
        """Get relations as dict for GraphJSON."""
        result = {}
        for name, config in cls.relations.items():
            rel = {"target": config.target, "cardinality": config.cardinality}
            if config.through:
                rel["kind"] = "through"
                rel["through"] = {
                    "model": config.target,
                    "relationship_type": config.through.static_filters.get("relationship_type", ""),
                    "parent_match_field": config.through.child_match_field,
                    "target_key_field": config.through.target_key_field,
                }
            if config.ref:
                rel["kind"] = "ref"
                rel["ref"] = {
                    "from_field": config.ref.from_field,
                    "to_field": config.ref.to_field,
                }
            result[name] = rel

        # Cross-service refs declared ON THE MODEL (`__cross_refs__`). Same
        # normalized ref-format as viewset.relations, but authored next to the
        # entity. Enforces the FK naming convention snake(target)+"_id".
        for cref in getattr(cls.model, "__cross_refs__", []) or []:
            field_name = cref.resolved_field()
            expected = f"{_snake_case(cref.target)}_id"
            if cref.field and cref.field != expected:
                # explicit override that deviates from convention — warn, allow
                import logging
                logging.getLogger(__name__).warning(
                    "[CrossRef] %s.%s deviates from convention (expected '%s'); "
                    "prefer renaming the column + migration.",
                    cls.model.__name__, cref.field, expected,
                )
            # validate the column actually exists on the model
            cols = getattr(cls.model, "__table__", None)
            if cols is not None and field_name not in cols.columns:
                raise ValueError(
                    f"[CrossRef] {cls.model.__name__}: FK column '{field_name}' "
                    f"not found (target={cref.target}). Rename the column to "
                    f"'{expected}' + migrate, or pass field= explicitly."
                )
            result[cref.resolved_name()] = {
                "target": cref.target,
                "cardinality": cref.cardinality,
                "kind": "ref",
                "ref": {"from_field": field_name, "to_field": cref.to_field},
            }

        # Polymorphic cross-service refs (`__poly_refs__`): id+type pair where
        # the type column names the target entity. kind="polymorphic".
        for pref in getattr(cls.model, "__poly_refs__", []) or []:
            id_field = pref.resolved_id_field()
            type_field = pref.resolved_type_field()
            cols = getattr(cls.model, "__table__", None)
            if cols is not None:
                for col in (id_field, type_field):
                    if col not in cols.columns:
                        raise ValueError(
                            f"[PolyRef] {cls.model.__name__}: column '{col}' "
                            f"not found for polymorphic relation '{pref.name}'."
                        )
            result[pref.name] = {
                # target is dynamic (per-row); list the allowed ones
                "target": None,
                "cardinality": "one",
                "kind": "polymorphic",
                "polymorphic": {
                    "id_field": id_field,
                    "type_field": type_field,
                    "targets": list(pref.targets),
                    "to_field": pref.to_field,
                },
            }
        return result

    @classmethod
    def get_access(cls) -> dict:
        """Get access config as dict."""
        # Handle both dataclass instance and class default
        access = cls.access
        if isinstance(access, type):
            access = AccessConfig.none()
        return access.as_dict()

    @classmethod
    def to_entity_dict(cls) -> dict:
        """Convert to entity dict for GraphJSON."""
        return {
            "service": cls.get_service(),
            "keys": cls.get_keys(),
            "table": cls.get_table_name(),
            "fields": cls.get_fields(),
            "relations": cls.get_relations(),
            "access": cls.get_access(),
        }


class RelationsViewSet(ModelViewSet):
    """
    ViewSet for relations service.

    In addition to being an entity itself, it can attach relations
    to other entities without modifying their viewsets.

    Example:
        class RelationshipViewSet(RelationsViewSet):
            model = Relationship
            service = "relations"

            attach = [
                # Person.ownedProperties -> [Property]
                AttachRelation(
                    parent_entity="Person",
                    name="ownedProperties",
                    target_entity="Property",
                    relationship_type="property_owner",
                ),
                # Property.owners -> [Person]
                AttachRelation(
                    parent_entity="Property",
                    name="owners",
                    target_entity="Person",
                    relationship_type="property_owner",
                ),
            ]
    """

    # Relations to attach to other entities
    attach: list[AttachRelation] = []

    @classmethod
    def get_attached_relations(cls) -> list[AttachRelation]:
        """Get list of relations to attach to other entities."""
        return cls.attach


# Fix dataclass default issue for class attributes
ModelViewSet.access = AccessConfig.none()
ModelViewSet.relations = {}
ModelViewSet.fields_exclude = []
ModelViewSet.filter_overrides = {}
ModelViewSet.cache = None
ModelViewSet.events = None
ModelViewSet.protected_fields = {}
RelationsViewSet.attach = []

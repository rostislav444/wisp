"""
Deterministic FK-target resolution — the fix for a live data-corruption bug.

THE INCIDENT (2026-08): `expand` is this platform's prescribed, documented
mechanism for loading related data without a per-row round trip (per-row
loading through the gateway is the measured scaling bottleneck, 5-10
rows/second). It worked by GUESSING a target entity name from the FK's
target TABLE name (`table_name_to_entity_name`, in `viewsets/base.py`), and
when that guess didn't match any registered entity, silently fell back to
guessing AGAIN from the query's `expand` key, against the ENTIRE 400+-entity
cross-service graph. Proven live: `{"StockBalance": {"expand": {"item":
[...]}}}}` returned `catalogue.Item` (a communal-service billing line) for
`item_id=1`, instead of `wherehouse.WarehouseItem` (a literal pipe) — no
error, no warning, just the wrong service's row, because both services
happen to register an entity whose name contains "Item". The mechanism:
`wherehouse_items` (real table) -> guessed `WherehouseItem` (wrong spelling,
matches this service's OWN historical table-name convention, not its
entity-naming convention) -> not a registered entity -> fallback strips
back down to the bare expand key "item" -> capitalizes to "Item" -> matches
`catalogue.Item` by accident.

THE FIX: an FK already names its target TABLE
(`Column.foreign_keys[0].column.table.name` — exact, not inferred).
Every registered entity already knows its own table
(`ModelViewSet.get_table_name()`, backed by SQLAlchemy's own mapper, exact,
not inferred). So resolving a FK's target entity is a plain lookup —
table name to the ONE entity whose `table` equals it — never a string
transform of a name, and never a second-guess based on how the CALLER
happened to spell the `expand` key.

This module runs that lookup exactly ONCE, after all services' schemas are
merged into one graph (`Gateway._discover_schemas`, `gateway.py`) — so it
has full cross-service visibility — and writes the answer into
`field["fk"]["target_entity"]` for every entity's every FK field. From then
on, `QueryValidator._find_expand_target_entity` (`core/validator.py`) does
nothing but read that value: no fallback, no per-query guessing. If a table
maps to zero or more than one registered entity, resolution is genuinely
ambiguous — this deliberately does NOT guess in that case either. It leaves
`target_entity` unset and records why in the returned `FkResolution`, so the
caller can log it and so `QueryValidator` can raise a loud, specific error
(naming the entity, field, and table) instead of ever returning a plausible
but potentially wrong row.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class UnresolvedFk:
    """One FK field that could not be resolved to exactly one entity."""
    entity: str
    field: str
    target_table: str
    candidates: list[str]  # 0 candidates = unmatched; 2+ = ambiguous

    @property
    def is_ambiguous(self) -> bool:
        return len(self.candidates) > 1

    def __str__(self) -> str:
        if self.is_ambiguous:
            return (
                f"{self.entity}.{self.field}: table '{self.target_table}' is "
                f"backed by {len(self.candidates)} registered entities "
                f"{self.candidates} — ambiguous, refusing to guess"
            )
        return (
            f"{self.entity}.{self.field}: table '{self.target_table}' is not "
            f"backed by any registered entity"
        )


@dataclass
class FkResolution:
    """Summary of one `resolve_fk_targets()` pass, for logging/diagnostics."""
    resolved: int = 0
    unresolved: list[UnresolvedFk] = field(default_factory=list)

    @property
    def ambiguous(self) -> list[UnresolvedFk]:
        return [u for u in self.unresolved if u.is_ambiguous]

    @property
    def unmatched(self) -> list[UnresolvedFk]:
        return [u for u in self.unresolved if not u.is_ambiguous]

    def summary(self) -> str:
        return (
            f"{self.resolved} resolved, {len(self.ambiguous)} ambiguous, "
            f"{len(self.unmatched)} unmatched (0 registered entities own "
            f"the target table)"
        )


def build_table_index(entities: dict) -> dict[str, list[str]]:
    """Map physical table name -> registered entity name(s) backed by it.

    A list (not a single value) on purpose: if two entities ever declare the
    same table, that IS the ambiguity `resolve_fk_targets` must refuse to
    paper over, so the index has to be able to represent it.
    """
    table_to_entities: dict[str, list[str]] = {}
    for entity_name, entity_def in entities.items():
        table = entity_def.get("table")
        if not table:
            continue
        table_to_entities.setdefault(table, []).append(entity_name)
    return table_to_entities


def resolve_fk_targets(entities: dict) -> FkResolution:
    """Resolve every FK field's `target_entity` from its `target_table`,
    matched against the tables of ALL currently-registered entities.

    Mutates `entities` in place:
      - Unambiguous match  -> `field["fk"]["target_entity"] = <entity name>`
      - Ambiguous / no match -> `target_entity` key is removed if present
        (never left stale) and `field["fk"]["target_candidates"]` records
        what WAS found (empty list = nothing), so a caller building an
        error message (`QueryValidator`) or reading `/__graph` for
        debugging doesn't have to redo the lookup.

    Idempotent and safe to call repeatedly on the same dict (each call
    recomputes the table index fresh from current `entities`, so it always
    reflects whichever services are registered right now — e.g. safe across
    `/__refresh`).

    Entities/fields with no `table` or no `fk` are left untouched.
    """
    table_to_entities = build_table_index(entities)
    report = FkResolution()

    for entity_name, entity_def in entities.items():
        fields_def = entity_def.get("fields") or {}
        for field_name, field_def in fields_def.items():
            fk = field_def.get("fk")
            if not fk:
                continue
            target_table = fk.get("target_table")
            if not target_table:
                # Nothing to resolve from — e.g. a hand-built graph (tests)
                # that never went through introspect_model_fields. Leave
                # whatever the caller already put there (if anything) alone.
                continue

            candidates = table_to_entities.get(target_table, [])
            if len(candidates) == 1:
                fk["target_entity"] = candidates[0]
                fk.pop("target_candidates", None)
                report.resolved += 1
            else:
                fk.pop("target_entity", None)
                fk["target_candidates"] = list(candidates)
                report.unresolved.append(
                    UnresolvedFk(
                        entity=entity_name,
                        field=field_name,
                        target_table=target_table,
                        candidates=list(candidates),
                    )
                )

    return report

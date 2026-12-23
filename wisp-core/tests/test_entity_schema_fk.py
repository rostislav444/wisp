"""Regression tests for `GET /__graph/entity/{entity}` (`api/router.py::
get_entity_schema`) — the SECOND, independent copy of the FK-target-guessing
anti-pattern that survived the `expand` fix (`core/fk_resolution.py`).

INCIDENT RECAP (see `core/fk_resolution.py` module docstring for the full
story): `expand` used to guess an FK's target entity from its target TABLE
name, and when that guess wasn't a registered entity, guessed AGAIN from the
query's `expand` key against the entire cross-service entity set. Proven
live: `StockBalance.item_id` resolved to `catalogue.Item` ("Холодна вода")
instead of `wherehouse.WarehouseItem` ("Труба поліпропіленова PP-R 20мм").

That path was fixed by making `resolve_fk_targets()` the single place a FK's
target is decided, matched by TABLE (a SQLAlchemy fact), never a name guess.
But `api/router.py::get_entity_schema` — the metadata endpoint used for
forms/pickers — carried its OWN private copy of the same naming-convention
guess (`find_related_entity()`, deleted) and never consulted the resolved
`fk.target_entity` at all. Confirmed live before the fix: it reported
`StockBalance.item_id`'s foreign key as `"Item"`.

These tests exercise the REAL, shipped `get_entity_schema()` and
`resolve_fk_targets()` — no reimplementation — against a hand-built graph
shaped like the real incident, plus the adversarial cases the naming guess
was vulnerable to: an ambiguous FK, an unmatched FK with a same-named decoy
entity sitting right there in the graph, and a cross-service `_id` field
with no real FK constraint at all (the platform's own documented convention
— see root `CLAUDE.md`: "Cross-service references are plain integer/string
IDs, NOT foreign keys").
"""

from __future__ import annotations

import inspect

import pytest

from supergraph.api.router import get_entity_schema
from supergraph.core.fk_resolution import resolve_fk_targets


def _field(type_="int", **kw):
    return {"type": type_, "filters": ["eq", "in"], "sortable": True, **kw}


def _entities() -> dict:
    """Mirrors the real live shapes: catalogue.Item (table catalogue_items),
    wherehouse.WarehouseItem (table wherehouse_items), wherehouse.StockBalance
    with a real FK `item_id -> wherehouse_items.id`, PLUS a `company_id` field
    with no `fk` metadata at all (a cross-service reference, exactly like the
    real `StockBalance.company_id`/every other `company_id` in this graph —
    never a real SQLAlchemy FK), PLUS an ambiguous FK (`Thing.foo_id`, two
    entities own `shared_table`), PLUS an entity with an explicitly declared
    relation (must keep working, untouched by this fix).
    """
    return {
        "Item": {
            "service": "catalogue",
            "table": "catalogue_items",
            "keys": ["id"],
            "fields": {"id": _field(), "name": _field("string")},
            "relations": {},
        },
        "WarehouseItem": {
            "service": "wherehouse",
            "table": "wherehouse_items",
            "keys": ["id"],
            "fields": {"id": _field(), "name": _field("string")},
            "relations": {},
        },
        "StockBalance": {
            "service": "wherehouse",
            "table": "wherehouse_stock_balances",
            "keys": ["id"],
            "fields": {
                "id": _field(),
                "item_id": _field(fk={"target_table": "wherehouse_items", "target_field": "id"}),
                # Cross-service reference, NO fk metadata — exactly like the
                # real StockBalance/every other entity's `company_id`.
                "company_id": _field(),
            },
            "relations": {},
        },
        "Foo": {
            "service": "svc_a", "table": "shared_table", "keys": ["id"],
            "fields": {"id": _field()}, "relations": {},
        },
        "Bar": {
            "service": "svc_b", "table": "shared_table", "keys": ["id"],
            "fields": {"id": _field()}, "relations": {},
        },
        "Thing": {
            "service": "svc_c", "table": "things", "keys": ["id"],
            "fields": {
                "id": _field(),
                "foo_id": _field(fk={"target_table": "shared_table", "target_field": "id"}),
            },
            "relations": {},
        },
        "Person": {
            "service": "person", "table": "persons", "keys": ["id"],
            "fields": {"id": _field(), "name": _field("string")},
            "relations": {},
        },
        "GuestAccessApplicationLike": {
            "service": "applications", "table": "guest_access_like", "keys": ["id"],
            "fields": {
                "id": _field(),
                # Explicitly declared relation — a real config value, not a
                # guess. No `fk` metadata (cross-service), resolved ONLY via
                # `relations`, exactly like the real `GuestAccessApplication.
                # created_by_person_id -> Person`.
                "created_by_person_id": _field(),
            },
            "relations": {
                "createdByPerson": {
                    "target": "Person",
                    "cardinality": "one",
                    "kind": "ref",
                    "ref": {"from_field": "created_by_person_id", "to_field": "id"},
                },
            },
        },
    }


class TestEntitySchemaNeverGuesses:
    """`get_entity_schema()` must read the single resolved answer, never
    re-derive one from a name."""

    async def test_stock_balance_item_id_reports_warehouse_item_not_catalogue_item(self):
        """The exact live repro from the incident report, at the metadata
        endpoint: `StockBalance.item_id`'s `foreignKey.entity` must be
        `WarehouseItem`, never `catalogue.Item` — this is the assertion that
        FAILS under the old `find_related_entity()` naming guess (it would
        return "Item", since `catalogue.Item` is a registered entity and
        "WarehouseItem" -> guessed "StockBalanceItem"/"Item"/"CompanyItem"
        candidates happen to include the bare "Item")."""
        entities = _entities()
        resolve_fk_targets(entities)

        result = await get_entity_schema("StockBalance", graph={"entities": entities})

        fk = result["fields"]["item_id"].get("foreignKey")
        assert fk is not None
        assert fk["entity"] == "WarehouseItem"
        assert fk["entity"] != "Item"
        assert result["fields"]["item_id"]["formType"] == "select"

    async def test_cross_service_id_field_with_no_real_fk_is_silent_not_guessed(self):
        """`company_id` has NO `fk` metadata (no real DB-level FK — it's a
        cross-service reference, per this platform's own documented
        convention). A decoy `Company` entity sits right there in the graph
        (exactly what the old naming guess would have matched). The endpoint
        must report nothing for it rather than fabricate a reference this
        service never declared and SQLAlchemy never saw."""
        entities = _entities()
        entities["Company"] = {
            "service": "company", "table": "companies", "keys": ["id"],
            "fields": {"id": _field()}, "relations": {},
        }
        resolve_fk_targets(entities)

        result = await get_entity_schema("StockBalance", graph={"entities": entities})

        field = result["fields"]["company_id"]
        assert "foreignKey" not in field
        assert "unresolvedForeignKey" not in field
        assert field["formType"] != "select"

    async def test_ambiguous_fk_is_not_guessed_and_is_surfaced_as_unresolved_not_omitted(self):
        """A real FK constraint exists (`foo_id -> shared_table`) but two
        entities (`Foo`, `Bar`) own that table — genuinely ambiguous.
        Must NOT fabricate a `foreignKey` (picking either would be a guess),
        but the fact that this IS a real, unresolved reference must still be
        visible — under the separate `unresolvedForeignKey` key, not
        silence, so it reads as "unknown" rather than "not a reference"."""
        entities = _entities()
        resolve_fk_targets(entities)

        result = await get_entity_schema("Thing", graph={"entities": entities})

        field = result["fields"]["foo_id"]
        assert "foreignKey" not in field
        assert field["formType"] != "select"
        unresolved = field.get("unresolvedForeignKey")
        assert unresolved is not None
        assert unresolved["targetTable"] == "shared_table"
        assert set(unresolved["candidates"]) == {"Foo", "Bar"}

    async def test_never_falls_back_to_a_same_named_decoy_entity_for_unmatched_fk(self):
        """Adversarial, mirrors `test_fk_resolution.py`'s validator-level
        equivalent one layer up: an entity literally named the way the OLD
        naming-convention guess would have constructed it ("Uom") sits right
        there in the graph, but is a completely unrelated entity/table. The
        endpoint must refuse to report it, not silently pick the decoy."""
        entities = _entities()
        entities["Uom"] = {
            "service": "some_other_service", "table": "some_other_table",
            "keys": ["id"], "fields": {"id": _field()}, "relations": {},
        }
        entities["StockMovementLike"] = {
            "service": "wherehouse", "table": "stock_movement_likes", "keys": ["id"],
            "fields": {
                "id": _field(),
                "uom_id": _field(fk={"target_table": "wherehouse_units_of_measure", "target_field": "id"}),
            },
            "relations": {},
        }
        resolve_fk_targets(entities)

        result = await get_entity_schema("StockMovementLike", graph={"entities": entities})

        field = result["fields"]["uom_id"]
        assert "foreignKey" not in field, (
            "must never silently resolve to the unrelated same-named decoy "
            "entity 'Uom' — this is exactly the old bug's shape"
        )
        unresolved = field.get("unresolvedForeignKey")
        assert unresolved is not None
        assert unresolved["candidates"] == []

    async def test_explicit_relation_still_wins_and_is_unaffected_by_the_fix(self):
        """A field resolved via an explicitly declared relation (real
        config, not a guess) must keep working exactly as before — this
        fix only removes the NAME-GUESSING fallback, not the legitimate
        explicit-relation path."""
        entities = _entities()
        resolve_fk_targets(entities)

        result = await get_entity_schema("GuestAccessApplicationLike", graph={"entities": entities})

        fk = result["fields"]["created_by_person_id"]["foreignKey"]
        assert fk["entity"] == "Person"
        assert fk["relationName"] == "createdByPerson"

    def test_guessing_helper_is_gone_not_narrowed(self):
        """Structural guard against reintroduction: the deleted
        `find_related_entity()` naming-guess helper (and the dead
        `table_name_to_entity_name()` it echoed in `viewsets/base.py`) must
        not come back, under this name or otherwise wired in."""
        # Pulled straight from `sys.modules` (rather than
        # `from supergraph.api import router` / `import supergraph.api.
        # router as router_module`) because `supergraph/api/__init__.py`
        # re-exports the `router` APIRouter *instance* under the attribute
        # name `router` on the `supergraph.api` package — any attribute-
        # based path to the submodule resolves to that instance instead.
        # `sys.modules` is keyed by dotted module name and is never shadowed
        # by that intra-package reassignment.
        import sys

        import supergraph.api.router  # noqa: F401 — ensures it's populated in sys.modules
        from supergraph.viewsets import base

        router_module = sys.modules["supergraph.api.router"]

        # `hasattr` is the real guard (no live callable/name survives).
        # Deliberately NOT asserting the bare string is absent from the
        # module source: `get_entity_schema`'s own comment names
        # `find_related_entity()` by name to document why it was deleted —
        # exactly the kind of incident-naming this codebase already does
        # for `table_name_to_entity_name` in `core/fk_resolution.py`'s
        # docstring — and that documentation is valuable, not a regression.
        assert not hasattr(router_module, "find_related_entity")
        assert not hasattr(base, "table_name_to_entity_name")
        assert inspect.getsource(get_entity_schema).count("def find_related_entity") == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))

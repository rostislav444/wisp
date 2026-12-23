"""Regression tests for deterministic FK-target resolution
(`core/fk_resolution.py`) — the fix for a live data-corruption incident.

INCIDENT RECAP: `expand` used to guess an FK's target entity from its target
TABLE name (`table_name_to_entity_name`), and when that guess wasn't a
registered entity, fell back to guessing AGAIN from the query's `expand`
key against the ENTIRE cross-service entity set
(`QueryValidator._find_expand_target_entity`, old code). Proven live:
`{"StockBalance": {"expand": {"item": [...]}}}` returned `catalogue.Item`
(a communal-service billing line, "Холодна вода") instead of
`wherehouse.WarehouseItem` ("Труба поліпропіленова PP-R 20мм") for
`item_id=1` — no error, just the wrong service's row, because both services
register an entity whose bare name is (or contains) "Item".

These tests exercise the REAL, shipped `resolve_fk_targets()` and
`QueryValidator` — no reimplementation of the algorithm — against hand-built
graphs shaped like the real incident (mirroring the actual service/table/
entity names involved) plus a couple of adversarial ones designed to fail
under the OLD fallback and must now either resolve correctly or refuse
loudly. All of this is pure-Python (no DB, no aiosqlite) so it runs in every
environment this suite runs in.
"""

from __future__ import annotations

import copy
import json

import pytest

from supergraph.core.fk_resolution import resolve_fk_targets
from supergraph.core.hcl import transform_graph_to_new_format
from supergraph.core.query_types import JSONQuery
from supergraph.core.validator import QueryValidator


# ───────────────────────── Fixtures: incident-shaped graph ─────────────────────────
# Mirrors the real live tables/entities exactly: catalogue.Item (table
# catalogue_items), wherehouse.WarehouseItem (table wherehouse_items,
# deliberately NOT named the way `table_name_to_entity_name` would guess),
# wherehouse.StockBalance (table wherehouse_stock_balances) with a real FK
# `item_id -> wherehouse_items.id`.

def _field(type_="int", **kw):
    return {"type": type_, "filters": ["eq", "in"], **kw}


def _incident_entities() -> dict:
    return {
        "Item": {
            "service": "catalogue",
            "table": "catalogue_items",
            "keys": ["id"],
            "fields": {
                "id": _field(),
                "name": _field("string"),
            },
            "relations": {},
        },
        "WarehouseItem": {
            "service": "wherehouse",
            "table": "wherehouse_items",
            "keys": ["id"],
            "fields": {
                "id": _field(),
                "name": _field("string"),
                "sku": _field("string"),
            },
            "relations": {},
        },
        "StockBalance": {
            "service": "wherehouse",
            "table": "wherehouse_stock_balances",
            "keys": ["id"],
            "fields": {
                "id": _field(),
                "item_id": _field(fk={"target_table": "wherehouse_items", "target_field": "id"}),
            },
            "relations": {},
        },
    }


# ───────────────────────── resolve_fk_targets: unit tests ─────────────────────────

class TestResolveFkTargets:
    def test_unambiguous_fk_resolves_to_the_one_entity_owning_the_table(self):
        entities = _incident_entities()
        report = resolve_fk_targets(entities)

        assert entities["StockBalance"]["fields"]["item_id"]["fk"]["target_entity"] == "WarehouseItem"
        assert report.resolved == 1
        assert report.unresolved == []

    def test_never_lands_on_the_wrong_services_same_named_entity(self):
        """The exact incident: the naive guess for table `wherehouse_items`
        ("WherehouseItem") does not exist, and the OLD fallback would have
        matched bare "Item" — a different service's entity. The new,
        table-driven resolver must never even consider that: it must land
        on WarehouseItem, and `catalogue.Item` must play no role at all."""
        entities = _incident_entities()
        resolve_fk_targets(entities)

        resolved = entities["StockBalance"]["fields"]["item_id"]["fk"]["target_entity"]
        assert resolved == "WarehouseItem"
        assert resolved != "Item"

    def test_ambiguous_table_leaves_target_entity_unset_and_records_candidates(self):
        entities = {
            "Foo": {"service": "svc_a", "table": "shared_table", "keys": ["id"],
                     "fields": {"id": _field()}, "relations": {}},
            "Bar": {"service": "svc_b", "table": "shared_table", "keys": ["id"],
                     "fields": {"id": _field()}, "relations": {}},
            "Thing": {
                "service": "svc_c", "table": "things", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "foo_id": _field(fk={"target_table": "shared_table", "target_field": "id"}),
                },
                "relations": {},
            },
        }
        report = resolve_fk_targets(entities)

        fk = entities["Thing"]["fields"]["foo_id"]["fk"]
        assert "target_entity" not in fk
        assert sorted(fk["target_candidates"]) == ["Bar", "Foo"]
        assert len(report.ambiguous) == 1
        assert len(report.unmatched) == 0
        assert report.resolved == 0

    def test_unmatched_table_leaves_target_entity_unset_with_empty_candidates(self):
        entities = {
            "Thing": {
                "service": "svc_c", "table": "things", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "uom_id": _field(fk={"target_table": "table_nobody_owns", "target_field": "id"}),
                },
                "relations": {},
            },
        }
        report = resolve_fk_targets(entities)

        fk = entities["Thing"]["fields"]["uom_id"]["fk"]
        assert "target_entity" not in fk
        assert fk["target_candidates"] == []
        assert len(report.unmatched) == 1
        assert len(report.ambiguous) == 0

    def test_self_referential_fk_resolves_to_own_entity(self):
        """Mirrors the real accounting.Account.parent_id -> gl_accounts.id
        self-reference, which the OLD guess mis-tagged "GlAccount"."""
        entities = {
            "Account": {
                "service": "accounting", "table": "gl_accounts", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "parent_id": _field(fk={"target_table": "gl_accounts", "target_field": "id"}),
                },
                "relations": {},
            },
        }
        report = resolve_fk_targets(entities)

        assert entities["Account"]["fields"]["parent_id"]["fk"]["target_entity"] == "Account"
        assert report.resolved == 1

    def test_fields_without_fk_or_entities_without_table_are_left_untouched(self):
        entities = {
            "NoTableYet": {
                "service": "svc", "keys": ["id"], "fields": {"id": _field()}, "relations": {},
            },
            "Plain": {
                "service": "svc", "table": "plains", "keys": ["id"],
                "fields": {"id": _field(), "name": _field("string")}, "relations": {},
            },
        }
        before = copy.deepcopy(entities)
        report = resolve_fk_targets(entities)

        assert entities == before
        assert report.resolved == 0
        assert report.unresolved == []

    def test_idempotent_across_repeated_calls(self):
        entities = _incident_entities()
        resolve_fk_targets(entities)
        snapshot = copy.deepcopy(entities)

        resolve_fk_targets(entities)
        resolve_fk_targets(entities)

        assert entities == snapshot

    def test_hand_built_fk_missing_target_table_is_left_alone_not_crashed(self):
        """Defensive: a hand-built graph (e.g. an older test elsewhere) that
        never went through `introspect_model_fields` might set `fk` without
        `target_table`. Must not raise — just can't resolve anything."""
        entities = {
            "Thing": {
                "service": "svc", "table": "things", "keys": ["id"],
                "fields": {"id": _field(), "foo_id": _field(fk={})},
                "relations": {},
            },
        }
        report = resolve_fk_targets(entities)
        assert report.resolved == 0
        assert report.unresolved == []
        assert "target_entity" not in entities["Thing"]["fields"]["foo_id"]["fk"]


# ───────────────────────── QueryValidator: expand resolution ─────────────────────────

def _validate_expand(entities: dict, entity: str, expand: dict):
    graph = {"entities": entities}
    q = JSONQuery(
        action="query", entity=entity, filters={},
        select={"fields": ["id"], "expand": expand},
    )
    return QueryValidator(graph).validate_and_normalize(q)


class TestExpandResolutionNeverGuesses:
    def test_stock_balance_item_expand_resolves_to_warehouse_item_not_catalogue_item(self):
        """The exact live repro from the incident report, at the
        validator level: `StockBalance.expand({"item": [...]})` must
        resolve to `wherehouse.WarehouseItem`, never `catalogue.Item`."""
        entities = _incident_entities()
        resolve_fk_targets(entities)

        errors, normalized = _validate_expand(entities, "StockBalance", {"item": ["id", "name"]})

        assert errors == []
        assert normalized is not None
        expand_node = normalized.select.expand["item"]
        assert expand_node.target_entity == "WarehouseItem"
        assert expand_node.fk_field == "item_id"

    def test_ambiguous_fk_refuses_naming_entity_field_and_table(self):
        entities = {
            "Foo": {"service": "svc_a", "table": "shared_table", "keys": ["id"],
                     "fields": {"id": _field()}, "relations": {}},
            "Bar": {"service": "svc_b", "table": "shared_table", "keys": ["id"],
                     "fields": {"id": _field()}, "relations": {}},
            "Thing": {
                "service": "svc_c", "table": "things", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "foo_id": _field(fk={"target_table": "shared_table", "target_field": "id"}),
                },
                "relations": {},
            },
        }
        resolve_fk_targets(entities)

        errors, normalized = _validate_expand(entities, "Thing", {"foo": ["id"]})

        assert normalized is None
        assert len(errors) == 1
        msg = errors[0]
        # Task requirement: message must name the entity, the field, and
        # the table it could not resolve.
        assert "Thing" in msg
        assert "foo_id" in msg
        assert "shared_table" in msg
        assert "ambiguous" in msg.lower()

    def test_unmatched_fk_refuses_naming_entity_field_and_table(self):
        entities = {
            "StockMovementLike": {
                "service": "wherehouse", "table": "things", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "uom_id": _field(fk={"target_table": "wherehouse_units_of_measure", "target_field": "id"}),
                },
                "relations": {},
            },
        }
        resolve_fk_targets(entities)  # no entity registers wherehouse_units_of_measure here

        errors, normalized = _validate_expand(entities, "StockMovementLike", {"uom": ["id"]})

        assert normalized is None
        assert len(errors) == 1
        msg = errors[0]
        assert "StockMovementLike" in msg
        assert "uom_id" in msg
        assert "wherehouse_units_of_measure" in msg
        assert "not backed by any registered entity" in msg

    def test_never_falls_back_to_a_same_named_decoy_entity(self):
        """Adversarial: an entity literally named "Uom" exists in the
        graph — exactly what the OLD naming-convention fallback would have
        matched for expand key "uom" — but it is a completely unrelated
        entity/table. Resolution must refuse, not silently pick the decoy.
        """
        entities = {
            "Uom": {
                "service": "some_other_service", "table": "some_other_table",
                "keys": ["id"], "fields": {"id": _field()}, "relations": {},
            },
            "StockMovementLike": {
                "service": "wherehouse", "table": "things", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "uom_id": _field(fk={"target_table": "wherehouse_units_of_measure", "target_field": "id"}),
                },
                "relations": {},
            },
        }
        resolve_fk_targets(entities)

        errors, normalized = _validate_expand(entities, "StockMovementLike", {"uom": ["id"]})

        assert normalized is None, (
            "must refuse rather than silently resolve to the unrelated "
            "same-named 'Uom' entity — this is exactly the old bug's shape"
        )
        assert any("StockMovementLike" in e and "uom_id" in e for e in errors)

    def test_requesting_a_field_the_correct_entity_lacks_is_a_normal_validation_error(self):
        """Companion to the live incident's second symptom (adding "sku" to
        the expand used to reveal resolution had silently landed on
        `catalogue.Item`, which has no "sku"). Once resolution is correct,
        asking for a field the target entity doesn't have is an ordinary
        "field not found" error against the RIGHT entity, `WarehouseItem`
        — never a report naming `Item`."""
        entities = _incident_entities()
        resolve_fk_targets(entities)

        errors, normalized = _validate_expand(
            entities, "StockBalance", {"item": ["id", "name", "does_not_exist"]}
        )

        assert normalized is None
        assert errors == [
            "StockBalance.item: field 'does_not_exist' not found in WarehouseItem"
        ]


# ───────────────────────── /__graph publishing (transform_graph_to_new_format) ─────────────────────────

class TestGraphPublishing:
    def test_table_survives_the_graph_shape_transform(self):
        entities = _incident_entities()
        resolve_fk_targets(entities)
        graph = {"version": 1, "services": {}, "entities": entities}

        out = transform_graph_to_new_format(graph)

        assert out["entities"]["StockBalance"]["table"] == "wherehouse_stock_balances"
        assert out["entities"]["WarehouseItem"]["table"] == "wherehouse_items"

    def test_resolved_target_entity_is_published_and_correct(self):
        entities = _incident_entities()
        resolve_fk_targets(entities)
        graph = {"version": 1, "services": {}, "entities": entities}

        out = transform_graph_to_new_format(graph)

        published_fk = out["entities"]["StockBalance"]["fields"]["item_id"]["fk"]
        assert published_fk["target_entity"] == "WarehouseItem"

    def test_unresolved_fk_is_never_published_with_a_fabricated_name(self):
        entities = _incident_entities()
        entities["Thing"] = {
            "service": "svc_c", "table": "things", "keys": ["id"],
            "fields": {
                "id": _field(),
                "uom_id": _field(fk={"target_table": "table_nobody_owns", "target_field": "id"}),
            },
            "relations": {},
        }
        resolve_fk_targets(entities)
        graph = {"version": 1, "services": {}, "entities": entities}

        out = transform_graph_to_new_format(graph)

        published_fk = out["entities"]["Thing"]["fields"]["uom_id"]["fk"]
        assert "target_entity" not in published_fk
        assert published_fk["target_candidates"] == []


# ───────────────────────── viewsets/base.py: introspection shape ─────────────────────────

class TestIntrospectionRecordsTableNotAGuess:
    def test_introspect_model_fields_stores_target_table_never_a_guessed_entity_name(self):
        from sqlalchemy import Column, ForeignKey, Integer
        from sqlalchemy.orm import DeclarativeBase

        from supergraph.viewsets.base import ModelViewSet, introspect_model_fields

        class _FkResBase(DeclarativeBase):
            pass

        class _FkResIncidentWarehouseItems(_FkResBase):
            __tablename__ = "fkres_incident_wherehouse_items"
            id = Column(Integer, primary_key=True)

        class _FkResIncidentStockBalance(_FkResBase):
            __tablename__ = "fkres_incident_stock_balances"
            id = Column(Integer, primary_key=True)
            item_id = Column(
                Integer, ForeignKey("fkres_incident_wherehouse_items.id"), nullable=False
            )

        fields = introspect_model_fields(_FkResIncidentStockBalance)
        fk = fields["item_id"]["fk"]

        assert fk["target_table"] == "fkres_incident_wherehouse_items"
        assert fk["target_field"] == "id"
        assert "target_entity" not in fk, (
            "introspect_model_fields must never guess an entity name from "
            "the table — that decision belongs solely to resolve_fk_targets() "
            "once the full cross-service graph is known"
        )

        class _FkResIncidentStockBalanceViewSet(ModelViewSet):
            model = _FkResIncidentStockBalance
            service = "wherehouse"

        assert _FkResIncidentStockBalanceViewSet.get_table_name() == "fkres_incident_stock_balances"
        entity_dict = _FkResIncidentStockBalanceViewSet.to_entity_dict()
        assert entity_dict["table"] == "fkres_incident_stock_balances"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))

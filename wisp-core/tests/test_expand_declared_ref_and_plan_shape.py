"""Regression tests for the three `expand` defects found reviewing the
supergraph core, plus the assembler key convention they all depend on.

What is pinned here (each test names the defect it would have caught):

1. **str-normalized attach keys** (`runtime/assembler.py`, standard single-hop
   branch). Cross-service refs carry no physical FK, so the two sides' id
   columns need not share a type: `StockDocument.counterparty_id` is a
   String(64) while `company.Counterparty.id` is an Integer. Raw comparison
   made `"5" != 5` and every such row attached `null` even though the child
   query had fetched the right row.

2. **declared-ref expand** (`core/validator.py`). A ref DECLARED on the model
   (`kind="ref"`, `cardinality="one"`) is a belongsTo edge and `expand` accepts
   it — but ONLY that: an undeclared name, a `cardinality="many"` relation, or
   a target that is not a registered entity must still be refused loudly. This
   is not the deleted name-guessing fallback.

3. **D1 — `to_field` is honoured** (`core/validator.py` →
   `NormalizedExpandNode.to_field` → `PlanStep.child_match_field`). The
   `relations` spelling of a ref has always used `ref.get("to_field", "id")`;
   `expand` read only `from_field` and the planner hardcoded `"id"`. Every
   declared ref in the product happens to point at `id` today, so the first one
   that did not would have assembled the WRONG rows in silence — no error, no
   empty result, just a join on the wrong column.

4. **No duplicated plan steps** (`runtime/planner.py`). `_plan_relations`
   plans `expand`/`inline` for the level it is handed, and `plan()` used to
   plan the ROOT level a second time on top of that. The executor does not
   deduplicate, so every root expand and every root inline cost two identical
   service round-trips.

5. **`inline` did not recurse `relations`** (`runtime/planner.py::_plan_inline`).
   The inline child's selection went to `_plan_expand` + `_plan_inline` only —
   the two calls that are merely the TAIL of `_plan_relations` — so the
   `relations` loop at its head never ran one level down. The validator
   normalized `inline{x{relations{y}}}` in full (`_normalize_selection`
   recurses into an inline sub-query, relations included), the plan carried no
   step for `y`, and the response came back without it: no error, no empty
   list, nothing. Fixed by handing the child's selection to `_plan_relations`
   itself — the same code path every other branch uses, and NOT a re-added
   duplicate: `_plan_relations` makes those two tail calls once, on its own.

Pure-Python: hand-built graphs, no DB and no aiosqlite, so these run wherever
the suite runs.
"""

from __future__ import annotations

from supergraph.core.fk_resolution import resolve_fk_targets
from supergraph.core.query_types import InternalQueryResponse, JSONQuery
from supergraph.core.validator import QueryValidator
from supergraph.runtime.assembler import ResponseAssembler
from supergraph.runtime.planner import PlanStep, QueryPlanner


def _field(type_="int", **kw):
    return {"type": type_, "filters": ["eq", "in"], **kw}


def _validate(entities: dict, entity: str, select: dict):
    graph = {"entities": entities}
    q = JSONQuery(action="query", entity=entity, filters={}, select=select)
    return QueryValidator(graph).validate_and_normalize(q)


def _plan(entities: dict, entity: str, select: dict) -> list[PlanStep]:
    graph = {"entities": entities}
    errors, normalized = _validate(entities, entity, select)
    assert errors == [], errors
    return QueryPlanner(graph).plan(normalized)


# ───────────────────── Graph shaped like the real cross-service ref ─────────────────────
# wherehouse.StockDocument.counterparty_id (String) → company.Counterparty.id
# (Integer), declared as a viewset relation because no cross-DB FK can exist.

def _cross_service_entities(to_field: str = "id", cardinality: str = "one") -> dict:
    return {
        "Counterparty": {
            "service": "company",
            "table": "counterparties",
            "keys": ["id"],
            "fields": {
                "id": _field(),
                "name": _field("string"),
                "edrpou": _field("string"),
            },
            "relations": {},
        },
        "StockDocument": {
            "service": "wherehouse",
            "table": "wherehouse_stock_documents",
            "keys": ["id"],
            "fields": {
                "id": _field(),
                "number": _field("string"),
                # No `fk` metadata: the target lives in another service's DB.
                "counterparty_id": _field("string"),
            },
            "relations": {
                "counterparty": {
                    "kind": "ref",
                    "cardinality": cardinality,
                    "target": "Counterparty",
                    "ref": {"from_field": "counterparty_id", "to_field": to_field},
                },
            },
        },
    }


# ───────────────────────────── 1. assembler key normalization ─────────────────────────────

class TestAttachKeysAreStringNormalized:
    """`str()` on BOTH sides of the index — see the comment block in
    `assembler._attach_children`."""

    def _attach(self, parent_rows, child_rows, cardinality="one"):
        parent = PlanStep(id="p", entity="StockDocument", service="wherehouse", filters=[])
        child = PlanStep(
            id="c", entity="Counterparty", service="company", filters=[],
            depends_on="p", parent_key_field="counterparty_id",
            child_match_field="id", attach_as="counterparty",
            cardinality=cardinality, is_expand=True,
            expand_fk_field="counterparty_id",
        )
        results = {
            "p": InternalQueryResponse(items=parent_rows, total=len(parent_rows)),
            "c": InternalQueryResponse(items=child_rows, total=len(child_rows)),
        }
        out = ResponseAssembler().assemble([parent, child], results)
        return out["data"]["items"]

    def test_string_fk_matches_integer_target_id(self):
        """The live repro: `"5"` on the document, `5` on the counterparty."""
        items = self._attach(
            parent_rows=[{"id": 1, "number": "ПН-1", "counterparty_id": "5"}],
            child_rows=[{"id": 5, "name": 'ТОВ "Постачальник"'}],
        )
        assert items[0]["counterparty"] == {"id": 5, "name": 'ТОВ "Постачальник"'}

    def test_integer_fk_matches_string_target_id(self):
        """Symmetry: normalization must work whichever side is the string."""
        items = self._attach(
            parent_rows=[{"id": 1, "counterparty_id": 5}],
            child_rows=[{"id": "5", "name": "Дзеркальний випадок"}],
        )
        assert items[0]["counterparty"]["name"] == "Дзеркальний випадок"

    def test_null_fk_attaches_null_not_a_wrong_row(self):
        """A row with no FK must get `None` — never the first child, and never
        a match against another row's `None` key."""
        items = self._attach(
            parent_rows=[
                {"id": 1, "counterparty_id": None},
                {"id": 2, "counterparty_id": "5"},
            ],
            child_rows=[{"id": 5, "name": "Є"}, {"id": None, "name": "Сміття"}],
        )
        assert items[0]["counterparty"] is None
        assert items[1]["counterparty"]["name"] == "Є"

    def test_unmatched_fk_attaches_null(self):
        items = self._attach(
            parent_rows=[{"id": 1, "counterparty_id": "999"}],
            child_rows=[{"id": 5, "name": "Не той"}],
        )
        assert items[0]["counterparty"] is None

    def test_many_cardinality_attaches_empty_list_not_null(self):
        items = self._attach(
            parent_rows=[{"id": 1, "counterparty_id": "999"}],
            child_rows=[{"id": 5, "name": "Не той"}],
            cardinality="many",
        )
        assert items[0]["counterparty"] == []


# ───────────────────────────── 2. declared-ref expand: accept / refuse ─────────────────────────────

class TestDeclaredRefExpand:
    def test_declared_one_ref_is_accepted_as_belongs_to(self):
        entities = _cross_service_entities()
        errors, normalized = _validate(
            entities, "StockDocument",
            {"fields": ["id", "number"], "expand": {"counterparty": ["id", "name"]}},
        )
        assert errors == []
        node = normalized.select.expand["counterparty"]
        assert node.target_entity == "Counterparty"
        assert node.fk_field == "counterparty_id"
        # The FK column is force-selected so the assembler can index by it.
        assert "counterparty_id" in normalized.select.fields

    def test_undeclared_name_is_refused_loudly(self):
        """No FK column, no declared relation → error, never a guess."""
        entities = _cross_service_entities()
        errors, normalized = _validate(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"supplier": ["id", "name"]}},
        )
        assert normalized is None
        assert len(errors) == 1
        # The message must name BOTH ways the edge could have been declared.
        assert "supplier_id" in errors[0]
        assert "kind=ref" in errors[0]
        assert "cardinality=one" in errors[0]
        assert "'supplier'" in errors[0]

    def test_cardinality_many_is_not_a_belongs_to(self):
        """A "many" relation stays with `relations`/`inline`; expanding it
        must refuse, not silently attach the first child."""
        entities = _cross_service_entities(cardinality="many")
        errors, normalized = _validate(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"counterparty": ["id", "name"]}},
        )
        assert normalized is None
        assert len(errors) == 1
        assert "counterparty" in errors[0]

    def test_unregistered_target_entity_is_refused(self):
        entities = _cross_service_entities()
        entities["StockDocument"]["relations"]["counterparty"]["target"] = "NoSuchEntity"
        errors, normalized = _validate(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"counterparty": ["id", "name"]}},
        )
        assert normalized is None
        assert len(errors) == 1

    def test_declared_from_field_missing_on_the_model_is_refused(self):
        entities = _cross_service_entities()
        entities["StockDocument"]["relations"]["counterparty"]["ref"]["from_field"] = "ghost_id"
        errors, normalized = _validate(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"counterparty": ["id", "name"]}},
        )
        assert normalized is None
        assert len(errors) == 1

    def test_physical_fk_still_wins_and_needs_no_declaration(self):
        """The declared-ref branch is a FALLBACK: it only runs when the FK
        path found nothing. A real FK must resolve exactly as before."""
        entities = {
            "Account": {
                "service": "accounting", "table": "gl_accounts", "keys": ["id"],
                "fields": {"id": _field(), "name": _field("string")}, "relations": {},
            },
            "JournalLine": {
                "service": "accounting", "table": "gl_journal_lines", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "debit": _field("float"),
                    "account_id": _field(fk={"target_table": "gl_accounts", "target_field": "id"}),
                },
                "relations": {},
            },
        }
        resolve_fk_targets(entities)
        errors, normalized = _validate(
            entities, "JournalLine",
            {"fields": ["id", "debit"], "expand": {"account": ["id", "name"]}},
        )
        assert errors == []
        assert normalized.select.expand["account"].target_entity == "Account"
        assert normalized.select.expand["account"].to_field == "id"


# ───────────────────────────── 3. D1 — `to_field` is honoured ─────────────────────────────

class TestDeclaredRefToFieldIsHonoured:
    """D1: the declared-ref branch read `from_field` and dropped `to_field`,
    while the planner hardcoded `child_match_field="id"`. Every declared ref in
    the product points at `id` today, so this never showed — the first one that
    did not would have joined on the wrong column with no error at all."""

    def test_to_field_reaches_the_normalized_node(self):
        entities = _cross_service_entities(to_field="edrpou")
        errors, normalized = _validate(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"counterparty": ["id", "name"]}},
        )
        assert errors == []
        assert normalized.select.expand["counterparty"].to_field == "edrpou"

    def test_to_field_reaches_the_plan_step_child_match_field(self):
        entities = _cross_service_entities(to_field="edrpou")
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"counterparty": ["id", "name"]}},
        )
        expand_steps = [s for s in steps if s.is_expand]
        assert len(expand_steps) == 1
        assert expand_steps[0].child_match_field == "edrpou"
        # And the match column must be FETCHED, even though nobody asked for it.
        assert "edrpou" in expand_steps[0].select_fields

    def test_default_to_field_is_id_when_the_ref_omits_it(self):
        entities = _cross_service_entities()
        del entities["StockDocument"]["relations"]["counterparty"]["ref"]["to_field"]
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"counterparty": ["id", "name"]}},
        )
        expand_steps = [s for s in steps if s.is_expand]
        assert expand_steps[0].child_match_field == "id"

    def test_to_field_naming_a_missing_column_is_refused_not_silently_joined(self):
        entities = _cross_service_entities(to_field="no_such_column")
        errors, normalized = _validate(
            entities, "StockDocument",
            {"fields": ["id"], "expand": {"counterparty": ["id", "name"]}},
        )
        assert normalized is None
        assert len(errors) == 1
        assert "no_such_column" in errors[0]

    def test_end_to_end_assembly_joins_on_to_field_not_on_id(self):
        """The proof the whole chain agrees: rows whose `id` differs from the
        join column must still attach correctly. Under the old code this
        attached `None` (or, worse, whatever row happened to carry that id)."""
        entities = _cross_service_entities(to_field="edrpou")
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id", "number"], "expand": {"counterparty": ["id", "name"]}},
        )
        root = next(s for s in steps if s.depends_on is None)
        expand = next(s for s in steps if s.is_expand)
        results = {
            root.id: InternalQueryResponse(
                items=[{"id": 1, "number": "ПН-1", "counterparty_id": "12345678"}], total=1
            ),
            expand.id: InternalQueryResponse(
                # id (777) deliberately unequal to the join value (edrpou).
                items=[{"id": 777, "name": "ТОВ «Ресторан»", "edrpou": "12345678"}], total=1
            ),
        }
        items = ResponseAssembler().assemble(steps, results)["data"]["items"]
        assert items[0]["counterparty"]["name"] == "ТОВ «Ресторан»"


# ───────────────────────────── 4. plan has no duplicate steps ─────────────────────────────

def _journal_entities() -> dict:
    entities = {
        "Account": {
            "service": "accounting", "table": "gl_accounts", "keys": ["id"],
            "fields": {"id": _field(), "name": _field("string")}, "relations": {},
        },
        "JournalEntry": {
            "service": "accounting", "table": "gl_journal_entries", "keys": ["id"],
            "fields": {"id": _field(), "description": _field("string")},
            "relations": {
                "lines": {
                    "kind": "ref", "cardinality": "many", "target": "JournalLine",
                    "ref": {"from_field": "id", "to_field": "journal_entry_id"},
                },
            },
        },
        "JournalLine": {
            "service": "accounting", "table": "gl_journal_lines", "keys": ["id"],
            "fields": {
                "id": _field(),
                "debit": _field("float"),
                "account_id": _field(fk={"target_table": "gl_accounts", "target_field": "id"}),
                "journal_entry_id": _field(
                    fk={"target_table": "gl_journal_entries", "target_field": "id"}
                ),
            },
            "relations": {},
        },
    }
    resolve_fk_targets(entities)
    return entities


def _signature(step: PlanStep) -> tuple:
    """What makes two steps the SAME fetch: same entity, same attachment,
    same parent, same link columns, same projection."""
    return (
        step.entity, step.service, step.attach_as, step.depends_on,
        step.parent_key_field, step.child_match_field,
        tuple(sorted(step.select_fields)), step.is_expand, step.is_inline,
        step.is_polymorphic, step.poly_type_value,
    )


def _assert_no_duplicates(steps: list[PlanStep]):
    seen = [_signature(s) for s in steps]
    assert len(seen) == len(set(seen)), (
        "duplicated plan steps — each one is an extra service round-trip:\n"
        + "\n".join(f"  {s.id} {_signature(s)}" for s in steps)
    )


class TestPlanHasNoDuplicateSteps:
    def test_root_expand_is_planned_once(self):
        entities = _journal_entities()
        steps = _plan(
            entities, "JournalLine",
            {"fields": ["id", "debit"], "expand": {"account": ["id", "name"]}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 2
        assert len([s for s in steps if s.is_expand]) == 1

    def test_root_inline_is_planned_once(self):
        entities = _journal_entities()
        steps = _plan(
            entities, "JournalEntry",
            {"fields": ["id"], "inline": {"journal_line": {"fields": ["id", "debit"]}}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 2
        assert len([s for s in steps if s.is_inline]) == 1

    def test_nested_expand_inside_a_relation_survives(self):
        """The tail of `_plan_relations` is the ONLY source of a nested
        expand's step — removing the duplicate must not have removed it."""
        entities = _journal_entities()
        steps = _plan(
            entities, "JournalEntry",
            {"fields": ["id"],
             "relations": {"lines": {"fields": ["id", "debit"],
                                     "expand": {"account": ["id", "name"]}}}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 3
        expand = [s for s in steps if s.is_expand]
        assert len(expand) == 1
        assert expand[0].entity == "Account"
        # It hangs off the LINES step, not off the root.
        assert expand[0].depends_on == steps[1].id

    def test_expand_inside_an_inline_survives(self):
        entities = _journal_entities()
        steps = _plan(
            entities, "JournalEntry",
            {"fields": ["id"],
             "inline": {"journal_line": {"fields": ["id", "debit"],
                                         "expand": {"account": ["id", "name"]}}}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 3
        assert [s.entity for s in steps] == ["JournalEntry", "JournalLine", "Account"]

    def test_root_expand_and_root_relation_coexist_without_duplicates(self):
        entities = _journal_entities()
        steps = _plan(
            entities, "JournalLine",
            {"fields": ["id", "debit"],
             "expand": {"account": ["id", "name"]}},
        )
        _assert_no_duplicates(steps)

    def test_polymorphic_branches_are_planned_once_each(self):
        entities = {
            "Property": {
                "service": "property", "table": "properties", "keys": ["id"],
                "fields": {"id": _field(), "name": _field("string")}, "relations": {},
            },
            "Vehicle": {
                "service": "vehicle", "table": "vehicles", "keys": ["id"],
                "fields": {"id": _field(), "plate": _field("string")}, "relations": {},
            },
            "Contract": {
                "service": "billing", "table": "billing_contracts", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "object_id": _field(),
                    "object_type": _field("string"),
                },
                "relations": {
                    "object": {
                        "kind": "polymorphic",
                        "polymorphic": {
                            "type_field": "object_type",
                            "id_field": "object_id",
                            "targets": ["Property", "Vehicle"],
                        },
                    },
                },
            },
        }
        steps = _plan(
            entities, "Contract",
            {"fields": ["id", "object_type", "object_id"],
             "relations": {"object": {"fields": ["id"]}}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 3  # root + one branch per target
        branches = sorted(s.poly_type_value for s in steps if s.is_polymorphic)
        assert branches == ["Property", "Vehicle"]

    def test_two_hop_provider_keeps_both_of_its_steps(self):
        entities = {
            "Relationship": {
                "service": "relations", "table": "relationships", "keys": ["id"],
                "fields": {
                    "id": _field(),
                    "subject_id": _field("string"),
                    "object_id": _field("string"),
                    "relationship_type": _field("string"),
                    "status": _field("string"),
                },
                "relations": {},
            },
            "Person": {
                "service": "person", "table": "persons", "keys": ["id"],
                "fields": {"id": _field(), "first_name": _field("string")}, "relations": {},
            },
            "Property": {
                "service": "property", "table": "properties", "keys": ["id"],
                "fields": {"id": _field(), "name": _field("string")},
                "relations": {
                    "owners": {
                        "kind": "provider", "cardinality": "many", "target": "Person",
                        "provider": "relations_db", "direction": "out",
                        "type": "property_owner", "status": "active",
                    },
                },
            },
        }
        graph = {
            "entities": entities,
            "relation_providers": {
                "relations_db": {
                    "entity": "Relationship", "service": "relations",
                    "subject_field": "subject_id", "object_field": "object_id",
                    "type_field": "relationship_type", "status_field": "status",
                },
            },
        }
        q = JSONQuery(
            action="query", entity="Property", filters={},
            select={"fields": ["id", "name"],
                    "relations": {"owners": {"fields": ["id", "first_name"]}}},
        )
        errors, normalized = QueryValidator(graph).validate_and_normalize(q)
        assert errors == [], errors
        steps = QueryPlanner(graph).plan(normalized)

        _assert_no_duplicates(steps)
        assert [s.entity for s in steps] == ["Property", "Relationship", "Person"]
        # The hop still attaches to the ORIGINAL parent, through the link step.
        assert steps[2].attach_to_step_id == steps[0].id
        assert steps[2].link_through_step_id == steps[1].id


# ───────────────────────── 5. `inline` recurses `relations` ─────────────────────────
# Defect: `_plan_inline` handed the child's selection to `_plan_expand` +
# `_plan_inline` only — the TAIL of `_plan_relations`, never its `relations`
# loop. `inline{x{relations{y}}}` validated, planned nothing for `y`, and came
# back missing it. Silence, not an error and not an empty list.


def _inline_relations_entities() -> dict:
    """Shaped like the live pair: a parent whose inline children each carry a
    DECLARED cross-service ref (no physical FK is possible across service DBs).

    StockDocument --inline--> StockDocumentLine --relations(ref)--> WarehouseItem
    and StockDocumentLine also has a real FK to PriceType, so the child level
    exercises `relations`, `expand` and `inline` together.
    """
    entities = {
        "WarehouseItem": {
            "service": "wherehouse", "table": "wherehouse_items", "keys": ["id"],
            "fields": {"id": _field(), "name": _field("string"), "sku": _field("string")},
            "relations": {},
        },
        "PriceType": {
            "service": "wherehouse", "table": "wherehouse_price_types", "keys": ["id"],
            "fields": {"id": _field(), "code": _field("string")},
            "relations": {},
        },
        "StockDocument": {
            "service": "wherehouse", "table": "wherehouse_stock_documents", "keys": ["id"],
            "fields": {"id": _field(), "number": _field("string")},
            "relations": {},
        },
        "StockDocumentLine": {
            "service": "wherehouse", "table": "wherehouse_stock_document_lines",
            "keys": ["id"],
            "fields": {
                "id": _field(),
                "qty": _field("float"),
                "item_id": _field(),
                "document_id": _field(
                    fk={"target_table": "wherehouse_stock_documents", "target_field": "id"}
                ),
                "price_type_id": _field(
                    fk={"target_table": "wherehouse_price_types", "target_field": "id"}
                ),
            },
            "relations": {
                # `relations` spelling — the one the planner used to drop.
                "warehouse_item": {
                    "kind": "ref", "cardinality": "one", "target": "WarehouseItem",
                    "ref": {"from_field": "item_id", "to_field": "id"},
                },
            },
        },
    }
    resolve_fk_targets(entities)
    return entities


class TestInlineRecursesRelations:
    def test_relations_under_inline_are_planned(self):
        """THE defect. Before the fix this plan had 2 steps and no
        WarehouseItem at all — the query was accepted and the data vanished."""
        entities = _inline_relations_entities()
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id", "number"],
             "inline": {"stock_document_line": {
                 "fields": ["id", "qty"],
                 "relations": {"warehouse_item": {"fields": ["id", "name"]}},
             }}},
        )
        _assert_no_duplicates(steps)
        assert [s.entity for s in steps] == [
            "StockDocument", "StockDocumentLine", "WarehouseItem"
        ]
        item = steps[2]
        # It hangs off the INLINE step, not off the root.
        assert item.depends_on == steps[1].id
        assert item.attach_as == "warehouse_item"
        assert item.cardinality == "one"
        # And it joins on the ref's own columns, not on a guessed "id".
        assert item.parent_key_field == "item_id"
        assert item.child_match_field == "id"

    def test_the_relation_step_is_not_silently_missing_for_many_cardinality(self):
        entities = _inline_relations_entities()
        entities["StockDocumentLine"]["relations"]["warehouse_item"]["cardinality"] = "many"
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"],
             "inline": {"stock_document_line": {
                 "fields": ["id"],
                 "relations": {"warehouse_item": {"fields": ["id"]}},
             }}},
        )
        assert len(steps) == 3
        assert steps[2].cardinality == "many"

    def test_relations_expand_and_inline_coexist_under_one_inline_child(self):
        """The child level must get ALL THREE, each exactly once — this is
        where a naive fix (adding `_plan_relations` NEXT TO the existing
        `_plan_expand`/`_plan_inline` calls) would double the expand step."""
        entities = _inline_relations_entities()
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"],
             "inline": {"stock_document_line": {
                 "fields": ["id", "qty"],
                 "relations": {"warehouse_item": {"fields": ["id", "name"]}},
                 "expand": {"price_type": ["id", "code"]},
             }}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 4
        assert len([s for s in steps if s.entity == "WarehouseItem"]) == 1
        assert len([s for s in steps if s.entity == "PriceType"]) == 1
        assert len([s for s in steps if s.is_expand]) == 1

    def test_relations_nested_two_levels_under_inline(self):
        """The recursion must keep going: a relation of a relation of an
        inline child."""
        entities = _inline_relations_entities()
        entities["WarehouseItem"]["fields"]["price_type_id"] = _field(
            fk={"target_table": "wherehouse_price_types", "target_field": "id"}
        )
        entities["WarehouseItem"]["relations"]["price_type"] = {
            "kind": "ref", "cardinality": "one", "target": "PriceType",
            "ref": {"from_field": "price_type_id", "to_field": "id"},
        }
        resolve_fk_targets(entities)
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"],
             "inline": {"stock_document_line": {
                 "fields": ["id"],
                 "relations": {"warehouse_item": {
                     "fields": ["id", "name"],
                     "relations": {"price_type": {"fields": ["id", "code"]}},
                 }},
             }}},
        )
        _assert_no_duplicates(steps)
        assert [s.entity for s in steps] == [
            "StockDocument", "StockDocumentLine", "WarehouseItem", "PriceType"
        ]
        assert steps[3].depends_on == steps[2].id

    def test_relations_under_a_nested_inline_survive(self):
        """inline → inline → relations: the deeper inline gets the same
        treatment, because it is planned by the very same call."""
        entities = _inline_relations_entities()
        # StockDocument.parent_id → StockDocument (self-nesting, like the live model)
        entities["StockDocument"]["fields"]["parent_id"] = _field(
            fk={"target_table": "wherehouse_stock_documents", "target_field": "id"}
        )
        resolve_fk_targets(entities)
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"],
             "inline": {"stock_document": {
                 "fields": ["id"],
                 "inline": {"stock_document_line": {
                     "fields": ["id"],
                     "relations": {"warehouse_item": {"fields": ["id", "name"]}},
                 }},
             }}},
        )
        _assert_no_duplicates(steps)
        assert [s.entity for s in steps] == [
            "StockDocument", "StockDocument", "StockDocumentLine", "WarehouseItem"
        ]
        assert steps[3].depends_on == steps[2].id

    def test_end_to_end_assembly_delivers_the_relation_under_inline(self):
        """The proof it is DATA, not just a step: assemble a full response and
        read the nested value out. Before the fix this key was absent."""
        entities = _inline_relations_entities()
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id", "number"],
             "inline": {"stock_document_line": {
                 "fields": ["id", "qty"],
                 "relations": {"warehouse_item": {"fields": ["id", "name"]}},
             }}},
        )
        root, line, item = steps
        results = {
            root.id: InternalQueryResponse(
                items=[{"id": 1, "number": "ПН-1"}], total=1
            ),
            line.id: InternalQueryResponse(
                items=[{"id": 10, "qty": 2.0, "document_id": 1, "item_id": 77}], total=1
            ),
            item.id: InternalQueryResponse(
                items=[{"id": 77, "name": "Борошно в/г"}], total=1
            ),
        }
        items = ResponseAssembler().assemble(steps, results)["data"]["items"]
        lines = items[0]["stock_document_line"]
        assert len(lines) == 1
        assert lines[0]["warehouse_item"] == {"id": 77, "name": "Борошно в/г"}

    def test_polymorphic_relation_under_inline_fans_out(self):
        """A polymorphic relation is planned by the same `relations` loop, so
        an inline child gets its fan-out too — one step per allowed target."""
        entities = _inline_relations_entities()
        entities["StockDocumentLine"]["fields"]["object_id"] = _field()
        entities["StockDocumentLine"]["fields"]["object_type"] = _field("string")
        entities["StockDocumentLine"]["relations"]["object"] = {
            "kind": "polymorphic",
            "polymorphic": {
                "type_field": "object_type",
                "id_field": "object_id",
                "targets": ["WarehouseItem", "PriceType"],
            },
        }
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"],
             "inline": {"stock_document_line": {
                 "fields": ["id", "object_type", "object_id"],
                 "relations": {"object": {"fields": ["id"]}},
             }}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 4  # root + inline child + one branch per target
        branches = sorted(s.poly_type_value for s in steps if s.is_polymorphic)
        assert branches == ["PriceType", "WarehouseItem"]
        for s in steps:
            if s.is_polymorphic:
                assert s.depends_on == steps[1].id


class TestInlineDedupIsIntact:
    """The dedup wave's result must survive this change: the shapes it fixed
    keep EXACTLY their step counts. `_plan_relations` still makes the
    expand/inline tail calls once, and `_plan_inline` no longer makes them
    itself."""

    def test_inline_without_relations_is_still_two_steps(self):
        entities = _journal_entities()
        steps = _plan(
            entities, "JournalEntry",
            {"fields": ["id"], "inline": {"journal_line": {"fields": ["id", "debit"]}}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 2

    def test_expand_inside_inline_is_still_exactly_one_step(self):
        """The shape `test_expand_inside_an_inline_survives` pins, re-checked
        from the other side: the expand must not have become two."""
        entities = _journal_entities()
        steps = _plan(
            entities, "JournalEntry",
            {"fields": ["id"],
             "inline": {"journal_line": {"fields": ["id", "debit"],
                                         "expand": {"account": ["id", "name"]}}}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 3
        assert len([s for s in steps if s.is_expand]) == 1

    def test_nested_inline_inside_inline_is_still_one_step_each(self):
        entities = _inline_relations_entities()
        entities["StockDocument"]["fields"]["parent_id"] = _field(
            fk={"target_table": "wherehouse_stock_documents", "target_field": "id"}
        )
        resolve_fk_targets(entities)
        steps = _plan(
            entities, "StockDocument",
            {"fields": ["id"],
             "inline": {"stock_document": {
                 "fields": ["id"],
                 "inline": {"stock_document_line": {"fields": ["id"]}},
             }}},
        )
        _assert_no_duplicates(steps)
        assert len(steps) == 3
        assert len([s for s in steps if s.is_inline]) == 2

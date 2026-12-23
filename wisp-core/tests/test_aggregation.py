"""Tests for server-side aggregation in /internal/query.

Two layers, no network:

1. Service SQL translation — `InternalRouter._handle_query` against an
   in-memory SQLite (aiosqlite) DB with a real Order/OrderLine schema. Covers
   sum/count/avg/min/max, group_by, aggregate+filter, aggregate+cross-entity
   filter, empty sets, the unchanged row-fetch path, and bad-field validation.

2. Gateway parsing/validation — `EntityQuery.from_dict` (flat + select form)
   and `QueryValidator` field checks.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import ForeignKey, Integer, Numeric, String, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from fastapi import HTTPException

from supergraph.core.query_types import (
    AggregateSpec,
    InternalQueryRequest,
    NormalizedFilter,
)
from supergraph.service.internal_api import InternalRouter


# ───────────────────────── Test schema ─────────────────────────

class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # company_id is String on purpose — exercises the schism coercion in
    # _coerce_filter_value (frontends pass the Company.id integer).
    company_id: Mapped[str] = mapped_column(String, nullable=False)
    outlet_id: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)

    lines: Mapped[list["OrderLine"]] = relationship(back_populates="order")


class OrderLine(Base):
    __tablename__ = "order_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False)
    sku: Mapped[str] = mapped_column(String, nullable=False)

    order: Mapped[Order] = relationship(back_populates="lines")


# Seed:  (id, company, outlet, amount, status)
ORDERS = [
    (1, "4", 10, Decimal("100.00"), "COMPLETED"),
    (2, "4", 10, Decimal("200.00"), "COMPLETED"),
    (3, "4", 20, Decimal("50.00"), "COMPLETED"),
    (4, "15", 30, Decimal("300.00"), "COMPLETED"),
    (5, "4", 10, Decimal("999.00"), "PENDING"),
]
# Lines: order 1 has sku "X", others "Y"
LINES = [(1, 1, "X"), (2, 2, "Y"), (3, 3, "Y"), (4, 4, "Y")]


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        for oid, cid, outlet, amount, status in ORDERS:
            s.add(Order(id=oid, company_id=cid, outlet_id=outlet, amount=amount, status=status))
        for lid, oid, sku in LINES:
            s.add(OrderLine(id=lid, order_id=oid, sku=sku))
        await s.commit()
        yield s
    await engine.dispose()


@pytest.fixture
def router() -> InternalRouter:
    # get_session is unused by _handle_query (session passed explicitly).
    return InternalRouter(Order, get_session=lambda: None)


def _completed() -> list[NormalizedFilter]:
    return [NormalizedFilter(field="status", op="eq", value="COMPLETED")]


# ───────────────────────── Aggregate SQL ─────────────────────────

async def test_sum(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=_completed(), fields=[],
        aggregate=[AggregateSpec(fn="sum", field="amount", label="total")],
    )
    resp = await router._handle_query(req, session)
    assert resp.items == [{"total": Decimal("650.00")}]
    assert resp.total == 1


async def test_count_star(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=_completed(), fields=[],
        aggregate=[AggregateSpec(fn="count", label="n")],
    )
    resp = await router._handle_query(req, session)
    assert resp.items == [{"n": 4}]


async def test_avg_min_max(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=_completed(), fields=[],
        aggregate=[
            AggregateSpec(fn="avg", field="amount", label="avg_check"),
            AggregateSpec(fn="min", field="amount", label="lo"),
            AggregateSpec(fn="max", field="amount", label="hi"),
        ],
    )
    resp = await router._handle_query(req, session)
    row = resp.items[0]
    assert float(row["avg_check"]) == pytest.approx(162.5)  # 650/4
    assert Decimal(row["lo"]) == Decimal("50.00")
    assert Decimal(row["hi"]) == Decimal("300.00")


async def test_group_by(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=_completed(), fields=[],
        group_by=["outlet_id"],
        aggregate=[
            AggregateSpec(fn="sum", field="amount", label="revenue"),
            AggregateSpec(fn="count", label="order_count"),
        ],
    )
    resp = await router._handle_query(req, session)
    by_outlet = {r["outlet_id"]: r for r in resp.items}
    assert by_outlet[10] == {"outlet_id": 10, "revenue": Decimal("300.00"), "order_count": 2}
    assert by_outlet[20] == {"outlet_id": 20, "revenue": Decimal("50.00"), "order_count": 1}
    assert by_outlet[30] == {"outlet_id": 30, "revenue": Decimal("300.00"), "order_count": 1}
    assert resp.total == 3  # total = number of groups


async def test_aggregate_with_filter_company_schism(router, session):
    # company_id is String; pass integers — must coerce in the filter path.
    req = InternalQueryRequest(
        entity="Order",
        filters=_completed() + [NormalizedFilter(field="company_id", op="in", value=[4])],
        fields=[],
        aggregate=[AggregateSpec(fn="sum", field="amount", label="total")],
    )
    resp = await router._handle_query(req, session)
    # company 4 COMPLETED: 100 + 200 + 50 = 350 (excludes company 15's 300)
    assert resp.items == [{"total": Decimal("350.00")}]


async def test_aggregate_with_cross_entity_filter(router, session):
    # Only order 1 has a line with sku "X".  lines__sku == "X".
    req = InternalQueryRequest(
        entity="Order",
        filters=[NormalizedFilter(field="lines__sku", op="eq", value="X")],
        fields=[],
        aggregate=[
            AggregateSpec(fn="sum", field="amount", label="total"),
            AggregateSpec(fn="count", label="n"),
        ],
    )
    resp = await router._handle_query(req, session)
    assert resp.items == [{"total": Decimal("100.00"), "n": 1}]


async def test_empty_set_count_zero_sum_none(router, session):
    req = InternalQueryRequest(
        entity="Order",
        filters=[NormalizedFilter(field="status", op="eq", value="NOPE")],
        fields=[],
        aggregate=[
            AggregateSpec(fn="count", label="n"),
            AggregateSpec(fn="sum", field="amount", label="total"),
        ],
    )
    resp = await router._handle_query(req, session)
    # No group_by → still a single summary row.
    assert resp.items == [{"n": 0, "total": None}]


async def test_default_output_key_without_alias(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=_completed(), fields=[],
        aggregate=[AggregateSpec(fn="sum", field="amount")],  # no "as"
    )
    resp = await router._handle_query(req, session)
    assert resp.items == [{"sum_amount": Decimal("650.00")}]


# ───────────────────────── Validation (400 not 500) ─────────────────────────

async def test_unknown_aggregate_field_400(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=[], fields=[],
        aggregate=[AggregateSpec(fn="sum", field="nonsense")],
    )
    with pytest.raises(HTTPException) as exc:
        await router._handle_query(req, session)
    assert exc.value.status_code == 400


async def test_unknown_group_by_field_400(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=[], fields=[],
        group_by=["nonsense"],
        aggregate=[AggregateSpec(fn="count", label="n")],
    )
    with pytest.raises(HTTPException) as exc:
        await router._handle_query(req, session)
    assert exc.value.status_code == 400


async def test_sum_without_field_400(router, session):
    req = InternalQueryRequest(
        entity="Order", filters=[], fields=[],
        aggregate=[AggregateSpec(fn="sum")],  # sum needs a field
    )
    with pytest.raises(HTTPException) as exc:
        await router._handle_query(req, session)
    assert exc.value.status_code == 400


# ───────────────────────── Non-aggregate path unchanged ─────────────────────────

async def test_row_fetch_path_unchanged(router, session):
    """No aggregate → ordinary row fetch, exactly as before."""
    req = InternalQueryRequest(
        entity="Order", filters=_completed(), fields=["id", "amount"],
        order=[], limit=None, offset=0,
    )
    resp = await router._handle_query(req, session)
    assert resp.total == 4
    assert len(resp.items) == 4
    assert all(set(item.keys()) == {"id", "amount"} for item in resp.items)


# ───────────────────────── Parser ─────────────────────────

def test_parser_flat_format():
    from supergraph.core.request_parser import EntityQuery

    eq = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "group_by": ["outlet_id"],
        "aggregate": [{"fn": "sum", "field": "amount", "as": "revenue"}],
    })
    assert eq.group_by == ["outlet_id"]
    assert eq.aggregate == [{"fn": "sum", "field": "amount", "as": "revenue"}]


def test_parser_select_format():
    from supergraph.core.request_parser import EntityQuery

    eq = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "select": {"fields": ["id"], "group_by": ["outlet_id"]},
        "aggregate": [{"fn": "count", "as": "n"}],
    })
    assert eq.group_by == ["outlet_id"]
    assert eq.aggregate == [{"fn": "count", "as": "n"}]


# ─────────────────── order/ordering alias (platform bug fix) ───────────────────
# Codegen historically printed `ordering?` in generated TS types; clients wrote
# that key, but the runtime only ever read `order` — silently dropping sort on
# ~63 live call sites. `EntityQuery.from_dict` now accepts both, `order` wins.

def test_parser_flat_format_ordering_alias_equivalent_to_order():
    from supergraph.core.request_parser import EntityQuery

    eq_ordering = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "ordering": ["-id"],
    })
    eq_order = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "order": ["-id"],
    })
    assert eq_ordering.order == ["-id"]
    assert eq_ordering.order == eq_order.order


def test_parser_flat_format_order_wins_over_ordering_when_both_present():
    from supergraph.core.request_parser import EntityQuery

    eq = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "order": ["id"],
        "ordering": ["-id"],
    })
    assert eq.order == ["id"]


def test_parser_select_format_ordering_alias_equivalent_to_order():
    from supergraph.core.request_parser import EntityQuery

    eq_ordering = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "select": {"fields": ["id"], "ordering": ["-id"]},
    })
    eq_order = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "select": {"fields": ["id"], "order": ["-id"]},
    })
    assert eq_ordering.order == ["-id"]
    assert eq_ordering.order == eq_order.order


def test_parser_select_format_order_wins_over_ordering_when_both_present():
    from supergraph.core.request_parser import EntityQuery

    eq = EntityQuery.from_dict("Order", {
        "filters": {"status__eq": "COMPLETED"},
        "select": {"fields": ["id"], "order": ["id"], "ordering": ["-id"]},
    })
    assert eq.order == ["id"]


def test_monolith_selfcall_ordering_alias_equivalent_to_order(monkeypatch):
    """Same alias, second entry point: the monolith self-call short-circuit
    (`_handle_self_query`) parses the raw gateway request dict directly —
    it bypasses `EntityQuery.from_dict` entirely — so it needs its own
    `order`/`ordering` fallback. See monolith_selfcall.py:128."""
    from supergraph.service import monolith_backend
    from supergraph.service.monolith_selfcall import _handle_self_query

    captured: list = []

    def fake_query_sync(request):
        captured.append(request.order)
        return {"items": [], "total": 0}

    monkeypatch.setattr(monolith_backend, "query_sync", fake_query_sync)

    _handle_self_query({"Order": {"fields": ["id"], "ordering": ["-id"]}})
    _handle_self_query({"Order": {"fields": ["id"], "order": ["-id"]}})
    _handle_self_query({"Order": {"fields": ["id"], "order": ["id"], "ordering": ["-id"]}})

    ordering_only, order_only, both = captured
    assert ordering_only == order_only  # ordering alias behaves exactly like order
    assert ordering_only[0].field == "id"
    assert ordering_only[0].dir == "desc"
    assert both[0].dir == "asc"  # order wins when both keys are present


# ───────────────────────── Validator ─────────────────────────

_GRAPH = {
    "entities": {
        "Order": {
            "service": "orders",
            "keys": ["id"],
            "fields": {
                "id": {"type": "int", "filters": ["eq", "in"]},
                "outlet_id": {"type": "int", "filters": ["eq", "in"]},
                "amount": {"type": "number", "filters": ["gte", "lte"]},
                "status": {"type": "string", "filters": ["eq"]},
            },
        }
    }
}


def _validate(node: dict):
    from supergraph.core.validator import QueryValidator
    from supergraph.core.query_types import JSONQuery

    q = JSONQuery(action="query", entity="Order",
                  filters=node.get("filters", {}),
                  select=node)
    return QueryValidator(_GRAPH).validate_and_normalize(q)


def test_validator_accepts_known_aggregate():
    errors, nq = _validate({
        "group_by": ["outlet_id"],
        "aggregate": [{"fn": "sum", "field": "amount", "as": "revenue"}],
    })
    assert errors == []
    assert nq.select.group_by == ["outlet_id"]
    assert nq.select.aggregate[0].output_key == "revenue"


def test_validator_rejects_unknown_group_by():
    errors, nq = _validate({
        "group_by": ["bogus"],
        "aggregate": [{"fn": "count", "as": "n"}],
    })
    assert nq is None
    assert any("group_by" in e and "bogus" in e for e in errors)


def test_validator_rejects_unknown_aggregate_field():
    errors, nq = _validate({
        "aggregate": [{"fn": "sum", "field": "bogus", "as": "x"}],
    })
    assert nq is None
    assert any("aggregate field" in e and "bogus" in e for e in errors)

"""Tests for EventConfig wiring into InternalRouter mutation handlers.

ADR inventory/004 A2 (wave-1-nomenclature): create/update/rewrite/delete on a
ViewSet that declares `events=EventConfig(...)` publish a Redis event after
successful commit. No network — `redis_publish` is monkeypatched to a
recorder so these tests exercise exactly the wiring (which handler calls
publish, with what channel/payload, after which commit) without needing a
live Redis.

Three properties are asserted throughout:
1. An entity WITHOUT `events` (the overwhelming majority) publishes nothing
   — zero behavior change is the whole point of this being opt-in.
2. Each of create/update/rewrite/delete publishes exactly once per affected
   row, on the channel `EventConfig.get_channel(operation)` names, with a
   payload built from `payload_fields`.
3. A publish failure (redis down, whatever) is swallowed — logged, not
   raised — so a broken event bus never fails the mutation that triggered it.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import Boolean, Integer, Numeric, String
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from supergraph.core.query_types import InternalMutationRequest, NormalizedFilter
from supergraph.messaging.events import EventConfig
from supergraph.service.internal_api import InternalRouter


# ───────────────────────── Test schema ─────────────────────────

class Base(DeclarativeBase):
    pass


class UnitOfMeasure(Base):
    __tablename__ = "units_of_measure"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    is_fractional: Mapped[bool] = mapped_column(Boolean, default=True)
    conversion_factor: Mapped[Decimal] = mapped_column(Numeric(15, 6), default=1)


class Plain(Base):
    """No events declared anywhere for this entity — the control group."""
    __tablename__ = "plain"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def recorder(monkeypatch):
    """Capture every (channel, payload) that would have hit Redis."""
    calls: list[tuple[str, dict]] = []

    async def _fake_publish(channel, data, redis_url=None):
        calls.append((channel, data))
        return 1

    monkeypatch.setattr(
        "supergraph.messaging.pubsub.redis_publish", _fake_publish
    )
    return calls


UOM_EVENTS = EventConfig(
    publish={"create": "catalogue.uom.upserted", "update": "catalogue.uom.upserted"},
    payload_fields=["id", "code", "name", "is_fractional", "conversion_factor"],
)


async def _get_session_dep():  # pragma: no cover - never actually called
    raise AssertionError("get_session dependency should not be invoked directly in these tests")


# ───────────────────────── create ─────────────────────────

@pytest.mark.asyncio
async def test_create_publishes_event(session, recorder):
    router = InternalRouter(UnitOfMeasure, _get_session_dep, events=UOM_EVENTS, entity_name="UnitOfMeasure")
    req = InternalMutationRequest(
        entity="UnitOfMeasure", operation="create",
        data={"code": "KG", "name": "Кілограм", "is_fractional": True},
    )
    resp = await router._handle_create(req, session)

    assert resp.count == 1
    assert len(recorder) == 1
    channel, payload = recorder[0]
    assert channel == "catalogue.uom.upserted"
    assert payload["operation"] == "create"
    assert payload["code"] == "KG"
    assert payload["id"] == resp.items[0]["id"]


@pytest.mark.asyncio
async def test_create_without_events_publishes_nothing(session, recorder):
    router = InternalRouter(Plain, _get_session_dep)  # no events= at all
    req = InternalMutationRequest(entity="Plain", operation="create", data={"name": "x"})
    await router._handle_create(req, session)

    assert recorder == []


# ───────────────────────── update ─────────────────────────

@pytest.mark.asyncio
async def test_update_publishes_event_per_row(session, recorder):
    session.add_all([
        UnitOfMeasure(id=1, code="KG", name="Кілограм", is_fractional=True),
        UnitOfMeasure(id=2, code="G", name="Грам", is_fractional=True),
    ])
    await session.commit()
    recorder.clear()

    router = InternalRouter(UnitOfMeasure, _get_session_dep, events=UOM_EVENTS, entity_name="UnitOfMeasure")
    req = InternalMutationRequest(
        entity="UnitOfMeasure", operation="update",
        data={"is_fractional": False},
        # Filter on a STABLE field (id), not the field being mutated:
        # _handle_update re-applies `filters` post-UPDATE to fetch the
        # "updated items" for its response/event payload — filtering on
        # is_fractional=True itself would (correctly, pre-existing
        # behavior) match zero rows after the flip to False.
        filters=[NormalizedFilter(field="id", op="in", value=[1, 2])],
    )
    resp = await router._handle_update(req, session)

    assert resp.count == 2
    assert len(recorder) == 2
    channels = {c for c, _ in recorder}
    assert channels == {"catalogue.uom.upserted"}
    payloads = {p["code"] for _, p in recorder}
    assert payloads == {"KG", "G"}
    assert all(p["operation"] == "update" for _, p in recorder)


@pytest.mark.asyncio
async def test_update_without_matching_publish_config_is_noop(session, recorder):
    """EventConfig declared but 'update' not in `publish` → no event."""
    create_only = EventConfig(publish={"create": "x.created"})
    session.add(Plain(id=1, name="a"))
    await session.commit()
    recorder.clear()

    router = InternalRouter(Plain, _get_session_dep, events=create_only, entity_name="Plain")
    req = InternalMutationRequest(
        entity="Plain", operation="update", data={"name": "b"},
        filters=[NormalizedFilter(field="id", op="eq", value=1)],
    )
    await router._handle_update(req, session)

    assert recorder == []


# ───────────────────────── rewrite ─────────────────────────

@pytest.mark.asyncio
async def test_rewrite_publishes_event(session, recorder):
    session.add(UnitOfMeasure(id=1, code="KG", name="Кілограм", is_fractional=True))
    await session.commit()
    recorder.clear()

    # UOM_EVENTS only declares create/update — rewrite needs its own
    # EventConfig entry to prove the "rewrite" branch specifically.
    rewrite_events = EventConfig(
        publish={"rewrite": "catalogue.uom.upserted"},
        payload_fields=["id", "code", "name", "is_fractional", "conversion_factor"],
    )
    router = InternalRouter(UnitOfMeasure, _get_session_dep, events=rewrite_events, entity_name="UnitOfMeasure")
    req = InternalMutationRequest(
        entity="UnitOfMeasure", operation="rewrite",
        data={"code": "KG", "name": "Кілограм (перейменовано)", "is_fractional": True},
        filters=[NormalizedFilter(field="id", op="eq", value=1)],
    )
    resp = await router._handle_rewrite(req, session)

    assert resp.count == 1
    assert len(recorder) == 1
    channel, payload = recorder[0]
    assert channel == "catalogue.uom.upserted"
    assert payload["operation"] == "rewrite"
    assert payload["name"] == "Кілограм (перейменовано)"


# ───────────────────────── delete ─────────────────────────

@pytest.mark.asyncio
async def test_delete_publishes_event_with_prefetched_snapshot(session, recorder):
    """The row is gone from the DB by publish time — payload must come from
    a pre-delete snapshot, not a post-commit getattr (which would 500 on an
    expired/deleted ORM instance)."""
    delete_events = EventConfig(
        publish={"delete": "catalogue.uom.deleted"},
        payload_fields=["id", "code", "name"],
    )
    session.add(UnitOfMeasure(id=1, code="KG", name="Кілограм", is_fractional=True))
    await session.commit()
    recorder.clear()

    router = InternalRouter(UnitOfMeasure, _get_session_dep, events=delete_events, entity_name="UnitOfMeasure")
    req = InternalMutationRequest(
        entity="UnitOfMeasure", operation="delete",
        filters=[NormalizedFilter(field="id", op="eq", value=1)],
    )
    resp = await router._handle_delete(req, session)

    assert resp.count == 1
    assert len(recorder) == 1
    channel, payload = recorder[0]
    assert channel == "catalogue.uom.deleted"
    assert payload["operation"] == "delete"
    assert payload["code"] == "KG"
    assert payload["id"] == 1


@pytest.mark.asyncio
async def test_delete_without_events_skips_prefetch_select(session, recorder, monkeypatch):
    """No events declared → the pre-fetch SELECT before DELETE is skipped
    entirely (perf: don't pay for a feature that's off)."""
    session.add(Plain(id=1, name="a"))
    await session.commit()
    recorder.clear()

    calls = {"select": 0}
    orig_execute = session.execute

    async def _counting_execute(stmt, *a, **kw):
        # Only count SELECTs (the DELETE statement itself also goes through
        # .execute — we just want to prove no *extra* SELECT was issued).
        if "SELECT" in str(stmt).upper():
            calls["select"] += 1
        return await orig_execute(stmt, *a, **kw)

    monkeypatch.setattr(session, "execute", _counting_execute)

    router = InternalRouter(Plain, _get_session_dep)  # no events
    req = InternalMutationRequest(
        entity="Plain", operation="delete",
        filters=[NormalizedFilter(field="id", op="eq", value=1)],
    )
    resp = await router._handle_delete(req, session)

    assert resp.count == 1
    assert calls["select"] == 0
    assert recorder == []


# ───────────────────────── failure isolation ─────────────────────────

@pytest.mark.asyncio
async def test_publish_failure_does_not_raise_or_break_mutation(session, monkeypatch):
    """Redis down / publish blows up → mutation still succeeds, error is
    swallowed (logged), never surfaced to the caller."""

    async def _boom(channel, data, redis_url=None):
        raise ConnectionError("redis unreachable")

    monkeypatch.setattr("supergraph.messaging.pubsub.redis_publish", _boom)

    router = InternalRouter(UnitOfMeasure, _get_session_dep, events=UOM_EVENTS, entity_name="UnitOfMeasure")
    req = InternalMutationRequest(
        entity="UnitOfMeasure", operation="create",
        data={"code": "KG", "name": "Кілограм", "is_fractional": True},
    )
    # Must not raise.
    resp = await router._handle_create(req, session)
    assert resp.count == 1

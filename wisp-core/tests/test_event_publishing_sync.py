"""Tests for `mutate_sync`'s event-publishing parity with async `mutate`.

wave-1-nomenclature FIX 2: `monolith_backend.mutate_sync` (the sync self-call
bridge a workflow greenlet uses — see `monolith_backend.py` module docstring)
reimplemented create/update/rewrite/delete inline and never consulted
`_EVENTS_MAP` at all, so an entity with `events=EventConfig(...)` wired would
silently publish on the async gateway CRUD path but NOT when the exact same
mutation ran through a workflow's sync self-call.

These tests exercise `_publish_event_sync` / `publish_model_event_sync`
directly against a real SQLite-backed sync session — no network, Redis is
monkeypatched to a recorder — mirroring the shape of
`test_event_publishing.py`'s async suite so the two stay comparable.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import Boolean, Integer, Numeric, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from supergraph.messaging.events import EventConfig, publish_model_event_sync
from supergraph.service import monolith_backend
from supergraph.service.internal_api import InternalRouter


# ───────────────────────── Test schema ─────────────────────────

class Base(DeclarativeBase):
    pass


class UnitOfMeasure(Base):
    __tablename__ = "units_of_measure_sync"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    is_fractional: Mapped[bool] = mapped_column(Boolean, default=True)
    conversion_factor: Mapped[Decimal] = mapped_column(Numeric(15, 6), default=1)


class Plain(Base):
    """No events declared anywhere for this entity — the control group."""
    __tablename__ = "plain_sync"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)


@pytest.fixture
def sync_session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture
def recorder(monkeypatch):
    """Capture every (channel, message) that would have hit Redis, without
    a real connection — patches the sync `redis.Redis.from_url(...)` client
    `publish_model_event_sync` constructs internally."""
    calls: list[tuple[str, str]] = []

    class _FakeRedis:
        def publish(self, channel, message):
            calls.append((channel, message))
            return 1

        def close(self):
            pass

    class _FakeRedisModule:
        Redis = type("Redis", (), {"from_url": staticmethod(lambda url: _FakeRedis())})

    monkeypatch.setitem(__import__("sys").modules, "redis", _FakeRedisModule())
    return calls


UOM_EVENTS = EventConfig(
    publish={"create": "catalogue.uom.upserted", "update": "catalogue.uom.upserted"},
    payload_fields=["id", "code", "name", "is_fractional", "conversion_factor"],
)


# ───────────────────────── publish_model_event_sync (unit) ─────────────────────────

def test_publish_model_event_sync_publishes_with_matching_wire_format(recorder):
    """Payload must decode with plain `json.loads` — same as the async path's
    `RedisPublisher.publish` (`json.dumps(data, ensure_ascii=False,
    default=str)`), since `SignalListener._dispatch` doesn't know which side
    produced the message."""
    import json

    row = UnitOfMeasure(id=1, code="KG", name="Кілограм", is_fractional=True,
                         conversion_factor=Decimal("1.000000"))
    publish_model_event_sync(UOM_EVENTS, "create", row)

    assert len(recorder) == 1
    channel, message = recorder[0]
    assert channel == "catalogue.uom.upserted"
    payload = json.loads(message)  # must not raise — byte-compatible with async wire format
    assert payload["operation"] == "create"
    assert payload["code"] == "KG"
    assert payload["conversion_factor"] == "1.000000"  # Decimal -> str via default=str


def test_publish_model_event_sync_noop_without_events(recorder):
    publish_model_event_sync(None, "create", UnitOfMeasure(id=1, code="KG", name="x"))
    assert recorder == []


def test_publish_model_event_sync_noop_when_operation_not_declared(recorder):
    create_only = EventConfig(publish={"create": "x.created"})
    publish_model_event_sync(create_only, "update", UnitOfMeasure(id=1, code="KG", name="x"))
    assert recorder == []


def test_publish_model_event_sync_swallows_publish_failure(monkeypatch):
    """Redis down / publish blows up → must not raise (mirrors the async
    path's best-effort contract in `InternalRouter._publish_event`)."""

    class _BoomRedis:
        def publish(self, channel, message):
            raise ConnectionError("redis unreachable")

        def close(self):
            pass

    class _BoomRedisModule:
        Redis = type("Redis", (), {"from_url": staticmethod(lambda url: _BoomRedis())})

    monkeypatch.setitem(__import__("sys").modules, "redis", _BoomRedisModule())

    # Must not raise.
    publish_model_event_sync(UOM_EVENTS, "create", UnitOfMeasure(id=1, code="KG", name="x"))


def test_publish_model_event_sync_accepts_dict_snapshot(recorder):
    """Delete path passes a plain dict snapshot (row already gone from DB by
    publish time) — `EventConfig.build_payload` supports this; confirm the
    sync publisher does too."""
    delete_events = EventConfig(publish={"delete": "catalogue.uom.deleted"},
                                 payload_fields=["id", "code"])
    publish_model_event_sync(delete_events, "delete", {"id": 1, "code": "KG"})

    assert len(recorder) == 1
    channel, _ = recorder[0]
    assert channel == "catalogue.uom.deleted"


# ───────────────────────── mutate_sync end-to-end ─────────────────────────

@pytest.fixture
def wired_entity_map(monkeypatch, sync_session_factory):
    """Register UnitOfMeasure/Plain in monolith_backend's global maps and
    point its sync session factory at our in-memory SQLite engine, exactly
    like a real service's `register_entities`/`register_events` at import
    time — then clean up after the test."""
    monkeypatch.setitem(monolith_backend._ENTITY_MAP, "UnitOfMeasureSync", UnitOfMeasure)
    monkeypatch.setitem(monolith_backend._ENTITY_MAP, "PlainSync", Plain)
    monkeypatch.setitem(monolith_backend._EVENTS_MAP, "UnitOfMeasureSync", UOM_EVENTS)
    # Plain intentionally gets NO EventConfig — the control group.

    import supergraph.service.db as db_module
    monkeypatch.setattr(db_module, "get_sync_session_factory", lambda: sync_session_factory)
    # monolith_backend imports get_sync_session_factory lazily inside each
    # function body (`from .db import get_sync_session_factory`), so
    # patching the db module's attribute is enough — no need to patch
    # monolith_backend's own namespace.


def _make_request(entity, operation, data=None, filters=None, response=None):
    from supergraph.core.query_types import InternalMutationRequest, NormalizedFilter

    return InternalMutationRequest(
        entity=entity, operation=operation, data=data or {},
        filters=[NormalizedFilter(**f) if isinstance(f, dict) else f for f in (filters or [])],
        response=response,
    )


def test_mutate_sync_create_publishes_event(wired_entity_map, recorder):
    req = _make_request("UnitOfMeasureSync", "create",
                         data={"code": "KG", "name": "Кілограм", "is_fractional": True})
    result = monolith_backend.mutate_sync("create", req)

    assert result["count"] == 1
    assert len(recorder) == 1
    channel, message = recorder[0]
    assert channel == "catalogue.uom.upserted"
    import json
    payload = json.loads(message)
    assert payload["operation"] == "create"
    assert payload["code"] == "KG"


def test_mutate_sync_create_without_events_publishes_nothing(wired_entity_map, recorder):
    req = _make_request("PlainSync", "create", data={"name": "x"})
    monolith_backend.mutate_sync("create", req)

    assert recorder == []


def test_mutate_sync_update_publishes_event(wired_entity_map, recorder):
    # Seed a row directly.
    create_req = _make_request("UnitOfMeasureSync", "create",
                                data={"code": "KG", "name": "Кілограм", "is_fractional": True})
    created = monolith_backend.mutate_sync("create", create_req)
    row_id = created["items"][0]["id"]
    recorder.clear()

    update_req = _make_request(
        "UnitOfMeasureSync", "update",
        data={"is_fractional": False},
        filters=[{"field": "id", "op": "eq", "value": row_id}],
    )
    result = monolith_backend.mutate_sync("update", update_req)

    assert result["count"] == 1
    assert len(recorder) == 1
    channel, message = recorder[0]
    assert channel == "catalogue.uom.upserted"
    import json
    payload = json.loads(message)
    assert payload["operation"] == "update"


def test_mutate_sync_delete_publishes_event_with_prefetched_snapshot(wired_entity_map, recorder):
    """Mirrors test_event_publishing.py's async delete test: the row is gone
    from the DB by publish time, so the payload must come from a pre-delete
    snapshot dict, not a post-commit getattr."""
    monkeypatch_events = EventConfig(publish={"delete": "catalogue.uom.deleted"},
                                      payload_fields=["id", "code", "name"])
    monolith_backend._EVENTS_MAP["UnitOfMeasureSync"] = monkeypatch_events

    create_req = _make_request("UnitOfMeasureSync", "create",
                                data={"code": "KG", "name": "Кілограм", "is_fractional": True})
    created = monolith_backend.mutate_sync("create", create_req)
    row_id = created["items"][0]["id"]
    recorder.clear()

    delete_req = _make_request(
        "UnitOfMeasureSync", "delete",
        filters=[{"field": "id", "op": "eq", "value": row_id}],
    )
    result = monolith_backend.mutate_sync("delete", delete_req)

    assert result["count"] == 1
    assert len(recorder) == 1
    channel, message = recorder[0]
    assert channel == "catalogue.uom.deleted"
    import json
    payload = json.loads(message)
    assert payload["operation"] == "delete"
    assert payload["code"] == "KG"
    assert payload["id"] == row_id

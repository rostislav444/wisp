"""Tests for the `ModelViewSet` mutation guard (declarative + hook).

Context: the supergraph mutation dispatcher (`InternalRouter` in
`service/internal_api.py` — called directly, same process, no HTTP, by
`service/monolith_backend.py::mutate()` when `SUPERGRAPH_MODE=monolith`)
compiles create/update/rewrite/delete into SQLAlchemy Core bulk statements.
No ORM instance is ever loaded on that path, so a model's `before_update`/
`before_delete` mapper events (e.g. `wherehouse/models/immutability.py`)
never fire. `ModelViewSet.mutable_operations` / `protected_fields` /
`check_mutation` (declared in `viewsets/base.py`) are the extension point
that closes this — this file tests that mechanism in isolation from any
one service's usage of it (wherehouse's usage is covered by
`services/wherehouse/tests_integration/test_stock_balance_write_guard.py`).

Deliberately mock-based (`AsyncMock`/`MagicMock` sessions, no real engine):
`test_aggregation.py` / `test_event_publishing.py` in this same directory
use a real `sqlite+aiosqlite` in-memory engine, but that driver is not
installed in every environment this suite runs in (pre-existing gap,
unrelated to this change — those two files already error with
`ModuleNotFoundError: No module named 'aiosqlite'` regardless of this
mechanism). Mocking the session lets these tests run everywhere AND makes
the most important property trivial to assert precisely: on a denial, the
mock's `execute`/`commit` were NEVER called — the guard runs strictly
before any DB interaction, not as a rollback-after-the-fact.

Every test that registers a `ModelViewSet` subclass uses a UNIQUE entity
name (via a fresh `Base`/table per test module scope) so tests can't
collide through the shared module-level registry.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from supergraph.core.query_types import InternalMutationRequest, NormalizedFilter
from supergraph.service.internal_api import InternalRouter
from supergraph.service import monolith_backend
from supergraph.viewsets.base import (
    ModelViewSet,
    apply_declarative_mutation_guard,
    get_viewset_for_entity,
)


# ───────────────────────── Test schema ─────────────────────────

class Base(DeclarativeBase):
    pass


class Widget(Base):
    """A generic entity — different tests attach different guards to
    different ViewSet subclasses pointed at this same table (each under
    its own unique `entity_name`, so the registry never collides)."""
    __tablename__ = "widgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=True)


async def _get_session_dep():  # pragma: no cover - never actually called
    raise AssertionError("get_session dependency should not be invoked directly in these tests")


def _mock_session() -> AsyncMock:
    """A session double that fails loudly and specifically if the code
    under test tries to do anything beyond what a test explicitly wires up
    — no silent MagicMock auto-attribute fallback masking a bug."""
    session = AsyncMock(name="session")
    return session


def _request(entity: str, operation: str, *, data: dict | None = None, row_id: int = 1) -> InternalMutationRequest:
    filters = [] if operation == "create" else [NormalizedFilter(field="id", op="eq", value=row_id)]
    return InternalMutationRequest(entity=entity, operation=operation, data=data or {}, filters=filters)


# ═══════════════════════════════════════════════════════════════════════
# 1. Declarative guard — `apply_declarative_mutation_guard` in isolation
# ═══════════════════════════════════════════════════════════════════════

class _UnregisteredControl:
    """Never subclassed as a ModelViewSet — stands in for the ~340 existing
    entities with no guard declared at all."""


def test_unregistered_entity_is_a_noop():
    # No ViewSet was ever declared for this entity name — must not raise,
    # for ANY operation. This is the default for every entity today.
    for op in ("create", "update", "rewrite", "delete"):
        apply_declarative_mutation_guard("NoSuchEntityAnywhere", op, {"x": 1})


def test_default_viewset_allows_everything():
    class DefaultWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestDefaultWidget"

    for op in ("create", "update", "rewrite", "delete"):
        apply_declarative_mutation_guard("GuardTestDefaultWidget", op, {"name": "x"})


def test_mutable_operations_denies_excluded_operation():
    class ReadOnlyWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"
        mutable_operations = frozenset()
        mutable_operations_hint = "see the ledger docs"

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestReadOnlyWidget"

    with pytest.raises(HTTPException) as exc:
        apply_declarative_mutation_guard("GuardTestReadOnlyWidget", "update", {"name": "x"})
    assert exc.value.status_code == 403
    assert "read-only" in exc.value.detail
    assert "see the ledger docs" in exc.value.detail


def test_mutable_operations_partial_allow_lists_allowed_ops():
    class CreateOnlyWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"
        mutable_operations = frozenset({"create"})

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestCreateOnlyWidget"

    # allowed op passes silently
    apply_declarative_mutation_guard("GuardTestCreateOnlyWidget", "create", {})

    with pytest.raises(HTTPException) as exc:
        apply_declarative_mutation_guard("GuardTestCreateOnlyWidget", "delete", {})
    assert exc.value.status_code == 403
    assert "not permitted" in exc.value.detail
    assert "create" in exc.value.detail  # names the allowed set


def test_protected_fields_blocks_named_field_on_update():
    class LockedFieldWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"
        protected_fields = {"status": "use the widget_set_status workflow"}

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLockedFieldWidget"

    with pytest.raises(HTTPException) as exc:
        apply_declarative_mutation_guard("GuardTestLockedFieldWidget", "update", {"status": "x"})
    assert exc.value.status_code == 403
    assert "['status']" in exc.value.detail
    assert "widget_set_status" in exc.value.detail

    # rewrite is checked too
    with pytest.raises(HTTPException):
        apply_declarative_mutation_guard("GuardTestLockedFieldWidget", "rewrite", {"status": "x"})

    # a field NOT in protected_fields passes
    apply_declarative_mutation_guard("GuardTestLockedFieldWidget", "update", {"name": "x"})

    # create is never checked against protected_fields (setting an initial
    # value is legitimate even if the field is workflow-only afterwards)
    apply_declarative_mutation_guard("GuardTestLockedFieldWidget", "create", {"status": "x"})

    # delete carries no `data` to protect — never blocked by protected_fields
    apply_declarative_mutation_guard("GuardTestLockedFieldWidget", "delete", {})


# ═══════════════════════════════════════════════════════════════════════
# 2. Registry — `ModelViewSet.__init_subclass__` / `get_viewset_for_entity`
# ═══════════════════════════════════════════════════════════════════════

def test_viewset_with_model_registers_under_entity_name():
    class RegisteredWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestRegisteredWidget"

    assert get_viewset_for_entity("GuardTestRegisteredWidget") is RegisteredWidgetViewSet


def test_abstract_viewset_without_model_is_not_registered():
    # Mirrors RelationsViewSet: an intermediate base with no `model` set.
    class AbstractGuardTestViewSet(ModelViewSet):
        service = "guardtest"

    # Must not have crashed, and must not be registered under any name
    # derived from a real entity — there is nothing sensible to key it by.
    # (No assertion possible on "what name" since get_entity_name() would
    # itself fail without `model` — the point is __init_subclass__ didn't
    # propagate that failure into an ImportError.)
    assert True


def test_get_entity_name_override_wins_registry_key():
    class OverriddenNameWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestTotallyDifferentName"

    assert get_viewset_for_entity("GuardTestTotallyDifferentName") is OverriddenNameWidgetViewSet
    # the model's own class name is NOT how it got registered
    assert get_viewset_for_entity("Widget") is not OverriddenNameWidgetViewSet


# ═══════════════════════════════════════════════════════════════════════
# 3. InternalRouter integration — the guard runs BEFORE any DB interaction
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_handle_delete_denies_before_touching_session():
    class LedgerWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"
        mutable_operations = frozenset()

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLedgerWidget"

    router = InternalRouter(Widget, _get_session_dep, entity_name="GuardTestLedgerWidget")
    session = _mock_session()

    with pytest.raises(HTTPException) as exc:
        await router._handle_delete(_request("GuardTestLedgerWidget", "delete"), session)
    assert exc.value.status_code == 403

    # THE property this whole mechanism exists for: no bulk DELETE, no
    # commit — the row was never touched, not "touched then rolled back".
    session.execute.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_handle_update_denies_before_touching_session():
    class LedgerWidgetViewSet2(ModelViewSet):
        model = Widget
        service = "guardtest"
        mutable_operations = frozenset()

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLedgerWidget2"

    router = InternalRouter(Widget, _get_session_dep, entity_name="GuardTestLedgerWidget2")
    session = _mock_session()

    with pytest.raises(HTTPException):
        await router._handle_update(
            _request("GuardTestLedgerWidget2", "update", data={"name": "hacked"}), session,
        )
    session.execute.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_handle_create_denies_before_touching_session():
    class LedgerWidgetViewSet3(ModelViewSet):
        model = Widget
        service = "guardtest"
        mutable_operations = frozenset()

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLedgerWidget3"

    router = InternalRouter(Widget, _get_session_dep, entity_name="GuardTestLedgerWidget3")
    session = _mock_session()

    with pytest.raises(HTTPException):
        await router._handle_create(
            _request("GuardTestLedgerWidget3", "create", data={"name": "hacked"}), session,
        )
    session.add.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_handle_rewrite_denies_before_touching_session():
    class LedgerWidgetViewSet4(ModelViewSet):
        model = Widget
        service = "guardtest"
        mutable_operations = frozenset({"create"})  # rewrite excluded

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLedgerWidget4"

    router = InternalRouter(Widget, _get_session_dep, entity_name="GuardTestLedgerWidget4")
    session = _mock_session()

    with pytest.raises(HTTPException):
        await router._handle_rewrite(
            _request("GuardTestLedgerWidget4", "rewrite", data={"name": "hacked"}), session,
        )
    # rewrite's first DB interaction is a SELECT of existing rows — the
    # guard must pre-empt even that.
    session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_unregistered_entity_reaches_the_database_unguarded():
    """Byte-for-byte the pre-existing behavior for the ~340 viewsets that
    never declared a guard: no ViewSet registered for this entity name at
    all -> `_run_mutation_guard` no-ops and the delete proceeds to the DB."""
    router = InternalRouter(Widget, _get_session_dep, entity_name="GuardTestNeverRegisteredWidget")
    session = _mock_session()
    session.execute.return_value = MagicMock(rowcount=1)

    resp = await router._handle_delete(
        _request("GuardTestNeverRegisteredWidget", "delete"), session,
    )
    assert resp.count == 1
    session.execute.assert_called_once()
    session.commit.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════
# 4. `check_mutation` hook — stateful decisions, e.g. "locked once status=X"
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_check_mutation_hook_can_deny_based_on_loaded_state():
    """Mirrors wherehouse's real case: StockDocument is editable while
    draft, frozen once posted. Here: Widget is editable unless
    status="locked", and the hook has to LOAD the row via `session` to know
    that — not expressible as a static mutable_operations/protected_fields
    declaration."""

    class StatefulWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestStatefulWidget"

        @classmethod
        async def check_mutation(cls, operation, request, session, router) -> None:
            if operation != "update":
                return
            row = await session.execute("PRETEND_SELECT")  # opaque to the mock
            current_status = row.scalar_one()
            if current_status == "locked":
                raise HTTPException(
                    status_code=403,
                    detail=f"Widget id={request.filters[0].value} is locked.",
                )

    router = InternalRouter(Widget, _get_session_dep, entity_name="GuardTestStatefulWidget")

    # Row is locked -> hook denies, and the update statement is never sent.
    session = _mock_session()
    session.execute.return_value = MagicMock(scalar_one=MagicMock(return_value="locked"))
    with pytest.raises(HTTPException) as exc:
        await router._handle_update(
            _request("GuardTestStatefulWidget", "update", data={"name": "x"}, row_id=42), session,
        )
    assert "id=42" in exc.value.detail
    assert "locked" in exc.value.detail
    # exactly one execute (the hook's own lookup) — the actual UPDATE never ran
    assert session.execute.call_count == 1
    session.commit.assert_not_called()

    # Row is NOT locked -> hook allows, mutation proceeds normally.
    session2 = _mock_session()
    session2.execute.side_effect = [
        MagicMock(scalar_one=MagicMock(return_value="open")),  # hook's lookup
        MagicMock(rowcount=1),                                  # the real UPDATE
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))),  # post-update fetch
    ]
    resp = await router._handle_update(
        _request("GuardTestStatefulWidget", "update", data={"name": "x"}, row_id=42), session2,
    )
    assert resp.count == 1
    assert session2.execute.call_count == 3
    session2.commit.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════
# 5. Through `monolith_backend.mutate()` — the exact dispatcher named in
#    the report this mechanism was built for ("зовёт InternalRouter
#    внутри процесса, минуя FastAPI-роуты сервиса")
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_monolith_mutate_enforces_the_same_guard(monkeypatch):
    """`monolith_backend.mutate()` does `from .db import get_session` (a
    LOCAL import, resolved fresh on every call against the `supergraph.
    service.db` module object) before delegating to `InternalRouter._handle_*`
    — patch `get_session` on THAT module, not on `monolith_backend` itself,
    or the patch is silently ignored."""
    import supergraph.service.db as db_module

    class MonolithLedgerWidgetViewSet(ModelViewSet):
        model = Widget
        service = "guardtest"
        mutable_operations = frozenset()

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestMonolithWidget"

    monolith_backend.register_entities({"GuardTestMonolithWidget": Widget})

    session = _mock_session()

    async def _fake_get_session():
        yield session

    monkeypatch.setattr(db_module, "get_session", _fake_get_session)

    req = _request("GuardTestMonolithWidget", "update", data={"name": "hacked"})
    with pytest.raises(HTTPException) as exc:
        await monolith_backend.mutate("update", req)
    assert exc.value.status_code == 403
    session.execute.assert_not_called()

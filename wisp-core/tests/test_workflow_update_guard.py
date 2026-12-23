"""Tests for `Workflow.update_where`'s guard — `ModelViewSet.
workflow_update_forbidden`.

Context: `update_where` compiles a Core-level bulk `update(model)...
values()`, executed via `session.execute(stmt)` — the EXACT same shape as
`InternalRouter._handle_update` (see `test_mutation_guard.py`), so it never
loads an ORM instance and a model's `before_update` mapper event never
fires. Unlike the gateway path, `Workflow` is TRUSTED, in-process code —
by design `update_where` must NOT consult `mutable_operations`/
`protected_fields`/`check_mutation` (those gate the untrusted gateway path
and exist precisely so trusted workflows like `lot_set_status` CAN write
`Lot.status` while an arbitrary gateway caller can't). It DOES consult the
separate, narrower `workflow_update_forbidden` flag — for entities where
"no direct write, from anyone" is a domain invariant (an append-only
ledger / its projection), not a caller-trust decision.

This file proves that separation holds:
  1. A model whose ViewSet sets `workflow_update_forbidden = True` ->
     `update_where` refuses (`ValueError`, this codebase's "refused, not
     crashed" convention), before ever touching the session.
  2. A model with `mutable_operations` restricted (the GATEWAY-path
     declaration) but `workflow_update_forbidden` left at its default ->
     `update_where` still succeeds — proves the two mechanisms are
     independent, not derived from one another.
  3. A model with neither declared (the default, matching all 6 existing
     `update_where` call sites in the repo today: period_closing,
     cancel_reservation, update_reservation_status, payroll_calculation,
     tax_report_poll, tax_report_submit) -> unaffected.

Mock-based (no real engine) for the same reason as `test_mutation_guard.py`
— see that file's docstring.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from supergraph.viewsets.base import ModelViewSet, is_workflow_update_forbidden
from supergraph.workflows.base import Workflow


class Base(DeclarativeBase):
    pass


class Ledger(Base):
    """Stands in for StockMovement/StockBalance: an append-only entity."""
    __tablename__ = "guard_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    comment: Mapped[str] = mapped_column(String, nullable=True)


class Booking(Base):
    """Stands in for Reservation: an ordinary entity whose ViewSet may
    restrict the GATEWAY path (mutable_operations) but is fully writable
    by trusted workflow code via update_where — the exact shape of the
    real `booking.cancel_reservation` / `update_reservation_status`
    workflows writing `Reservation.status`."""
    __tablename__ = "guard_booking"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String, nullable=True)


class Plain(Base):
    """No ViewSet registered at all — the default for entities with no
    guard of any kind declared."""
    __tablename__ = "guard_plain"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=True)


class _TestWorkflow(Workflow):
    name = "guardtest.workflow"

    async def execute(self, input, session):  # pragma: no cover - not exercised
        raise NotImplementedError


def _mock_session() -> AsyncMock:
    return AsyncMock(name="session")


# ═══════════════════════════════════════════════════════════════════════
# 1. workflow_update_forbidden = True -> refuses, before touching session
# ═══════════════════════════════════════════════════════════════════════

def test_ledger_viewset_registers_workflow_update_forbidden():
    class LedgerViewSet(ModelViewSet):
        model = Ledger
        service = "guardtest"
        workflow_update_forbidden = True

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLedger"

    assert is_workflow_update_forbidden(Ledger) is True


@pytest.mark.asyncio
async def test_update_where_refuses_for_workflow_update_forbidden_model():
    class LedgerViewSet2(ModelViewSet):
        model = Ledger
        service = "guardtest"
        workflow_update_forbidden = True

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLedger2"

    wf = _TestWorkflow()
    session = _mock_session()

    with pytest.raises(ValueError, match="update_where\\(\\) is forbidden"):
        await wf.update_where(session, Ledger, {"id": 1}, comment="hacked")

    # THE property this exists for: no bulk UPDATE was ever sent.
    session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_refusal_is_a_value_error_not_a_crash(monkeypatch):
    """`Workflow.run()` treats a plain ValueError (not ValidationError) as
    a deliberate business refusal -> WorkflowResult(success=False,
    error_kind="refused"), never a stack-trace-logged exception. Confirms
    `update_where`'s guard integrates with that existing contract instead
    of inventing a new error shape."""
    class LedgerViewSet3(ModelViewSet):
        model = Ledger
        service = "guardtest"
        workflow_update_forbidden = True

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestLedger3"

    class _RefusalWorkflow(Workflow):
        name = "guardtest.refusal"

        async def execute(self, input, session):
            await self.update_where(session, Ledger, {"id": 1}, comment="x")
            return {}

    wf = _RefusalWorkflow()
    session = _mock_session()
    result = await wf.run({}, session)

    assert result.success is False
    assert result.error_kind == "refused"
    session.rollback.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════
# 2. mutable_operations restricted (gateway path) does NOT leak into
#    update_where — the two mechanisms are independent
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_gateway_restricted_entity_still_updatable_by_workflow():
    """Mirrors the REAL shape of `Reservation`/`StockDocument`: the
    ViewSet may restrict what an untrusted gateway caller can do
    (`mutable_operations`/`protected_fields`), while trusted workflow code
    keeps full access via `update_where` — that's the entire point of the
    two-mechanism split the coordinator asked for."""
    class BookingViewSet(ModelViewSet):
        model = Booking
        service = "guardtest"
        # Gateway-path restriction present ...
        protected_fields = {"status": "use the cancel_reservation workflow"}
        # ... but workflow_update_forbidden is NOT set (stays at the
        # class default, False) -> update_where must be unaffected.

        @classmethod
        def get_entity_name(cls) -> str:
            return "GuardTestBooking"

    assert is_workflow_update_forbidden(Booking) is False

    wf = _TestWorkflow()
    session = _mock_session()
    session.execute.return_value = MagicMock(rowcount=1)

    # Exact shape of cancel_reservation.py's real call.
    count = await wf.update_where(
        session, Booking, {"id": 42},
        status="CANCELLED", cancellation_reason="test",
    )
    assert count == 1
    session.execute.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════
# 3. No ViewSet registered at all -> default, unaffected (today's ~340
#    entities, and every one of the 6 real update_where call sites)
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_unregistered_entity_update_where_unaffected():
    assert is_workflow_update_forbidden(Plain) is False

    wf = _TestWorkflow()
    session = _mock_session()
    session.execute.return_value = MagicMock(rowcount=3)

    count = await wf.update_where(session, Plain, {"name": "x"}, name="y")
    assert count == 3
    session.execute.assert_called_once()

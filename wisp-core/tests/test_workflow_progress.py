"""WS-2 — `Workflow.report_progress()` + async-runner progress plumbing.

No real DB / no real redis: `report_progress`'s DB-write path only needs an
async-generator `get_session` yielding an object with `.execute/.commit/
.rollback` (a fake row-holder is enough to prove the write happens); redis
is faked via monkeypatching `redis.asyncio.from_url` so we can assert on
published frames without a live server. Covers the current workflow-progress
contract:

  1. report_progress() under a job updates the WorkflowJob row (done/total/
     note) via its OWN short transaction.
  2. report_progress() outside a job (no job_id in context) is a no-op on
     the DB side — never raises, even with no `_get_session` at all.
  3. report_progress() always publishes a JobProgress frame when redis is
     configured, job or no job.
  4. AsyncWorkflowRunner publishes a terminal JobProgress frame
     (status="completed"/"failed") carrying the row's last known
     done/total/note.
  5. The JobProgressSubscription schema (shared/job_progress.py) is a valid
     Subscription (importable here without a live service — see path hack).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from sqlalchemy import Column, Integer
from sqlalchemy.orm import DeclarativeBase

from supergraph.workflows.async_runner import (
    AsyncWorkflowRunner,
    JOB_STATUS_COMPLETED,
    JOB_STATUS_FAILED,
    current_job_id,
)
from supergraph.workflows.base import Workflow


# Only the async test functions need this marker; `test_job_progress_
# subscription_schema_valid` at the bottom is plain sync and left unmarked.
async_test = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Fakes — no real DB, no real redis.
# ---------------------------------------------------------------------------


class FakeJobRow:
    """Stand-in for a WorkflowJobMixin row — only the columns this module touches."""

    def __init__(self, id: int, workflow_name: str = "demo.workflow"):
        self.id = id
        self.workflow_name = workflow_name
        self.status = "RUNNING"
        self.progress_done: Optional[int] = None
        self.progress_total: Optional[int] = None
        self.progress_note: Optional[str] = None
        self.input_payload: dict = {}
        self.result = None
        self.error = None
        self.error_kind = None
        self.error_details = None
        self.completed_at = None
        self.updated_at = None


class _FakeBase(DeclarativeBase):
    pass


class FakeJobModel(_FakeBase):
    """Minimal REAL mapped class standing in for `WorkflowJob`.

    `select(self._job_model).where(self._job_model.id == job_id)` (both in
    `report_progress` and `AsyncWorkflowRunner`) needs an actual SQLAlchemy
    ORM class to build a `Select` — a plain Python stub with an `id`
    attribute isn't accepted by `sqlalchemy.select()`. No DB is ever hit:
    `FakeSession.execute()` below ignores the statement entirely and hands
    back the pre-seeded row.
    """

    __tablename__ = "fake_workflow_jobs"
    id = Column(Integer, primary_key=True)


class FakeResult:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class FakeSession:
    """Minimal async session: `execute()` always returns the single row
    this test seeded; `commit`/`rollback` are no-ops recorded for assertions.
    """

    def __init__(self, row: Optional[FakeJobRow]):
        self.row = row
        self.committed = False
        self.rolled_back = False

    async def execute(self, stmt):
        return FakeResult(self.row)

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


def make_get_session(row: Optional[FakeJobRow]):
    """Factory for a `get_session` matching the `async for session in
    get_session(): ...` shape used throughout supergraph (see
    `supergraph/service/database.py::get_session`).
    """
    session = FakeSession(row)

    async def get_session():
        yield session

    get_session.session = session  # expose for assertions
    return get_session


class FakePubSubClient:
    """Stand-in for `redis.asyncio.Redis` — records every publish() call."""

    def __init__(self):
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel: str, payload: str):
        self.published.append((channel, payload))
        return 1

    async def aclose(self):
        pass


@pytest.fixture
def fake_redis(monkeypatch):
    """Patch `redis.asyncio.from_url` (imported locally inside
    report_progress/_publish_terminal_frame) to return one recording client.
    """
    import redis.asyncio as aioredis

    client = FakePubSubClient()
    monkeypatch.setattr(aioredis, "from_url", lambda *a, **kw: client)
    return client


class DemoWorkflow(Workflow):
    name = "demo.workflow"
    description = "test-only workflow"


# ---------------------------------------------------------------------------
# 1. report_progress() under a job persists to the row + publishes.
# ---------------------------------------------------------------------------


@async_test
async def test_report_progress_under_job_updates_row_and_publishes(fake_redis):
    row = FakeJobRow(id=42)
    get_session = make_get_session(row)

    wf = DemoWorkflow()
    wf.configure(redis_url="redis://fake:6379", job_model=FakeJobModel, get_session=get_session)
    wf._progress_input = {"company_id": "14"}

    token = current_job_id.set(42)
    try:
        await wf.report_progress(done=2, total=5, note="Розпізнано 5 рядків")
    finally:
        current_job_id.reset(token)

    # (a) DB write happened, in the fake session's own "transaction".
    assert row.progress_done == 2
    assert row.progress_total == 5
    assert row.progress_note == "Розпізнано 5 рядків"
    assert get_session.session.committed is True

    # (b) redis publish happened immediately with the JobProgress contract shape.
    assert len(fake_redis.published) == 1
    channel, payload = fake_redis.published[0]
    assert channel == "job.progress.company:14"
    assert '"job_id": 42' in payload or '"job_id":42' in payload
    assert '"status": "running"' in payload or '"status":"running"' in payload
    assert '"done": 2' in payload or '"done":2' in payload
    assert '"company_id": "14"' in payload or '"company_id":"14"' in payload


# ---------------------------------------------------------------------------
# 2. report_progress() outside a job context: DB no-op, never raises.
# ---------------------------------------------------------------------------


@async_test
async def test_report_progress_outside_job_is_db_noop(fake_redis):
    row = FakeJobRow(id=99)
    get_session = make_get_session(row)

    wf = DemoWorkflow()
    wf.configure(redis_url="redis://fake:6379", job_model=FakeJobModel, get_session=get_session)
    wf._progress_input = {}

    # current_job_id is unset (default None) — simulates a plain sync
    # `POST /workflows/{name}` call, not an async-job run.
    assert current_job_id.get() is None

    await wf.report_progress(done=1, total=3, note="ignored")

    # Row untouched — report_progress must not silently attribute progress
    # to a job that isn't actually running.
    assert row.progress_done is None
    assert row.progress_total is None
    assert row.progress_note is None

    # Redis still gets a frame (best-effort telemetry is unconditional per
    # spec — "ВСЕГДА (если redis сконфигурен) немедленно publish"), but with
    # job_id=None so a subscriber can tell it wasn't a tracked job.
    assert len(fake_redis.published) == 1
    _, payload = fake_redis.published[0]
    assert '"job_id": null' in payload or '"job_id":null' in payload


@async_test
async def test_report_progress_without_job_model_or_session_never_raises():
    """A workflow that never got `configure(job_model=..., get_session=...)`
    (e.g. a service with no async-runner at all) must not blow up — this is
    the "no async-runner configured" no-op path.
    """
    wf = DemoWorkflow()
    wf._progress_input = {"company_id": "1"}
    # No redis_url either — the (b) publish branch must also no-op cleanly.
    await wf.report_progress(done=1, total=1, note="no crash please")
    # If we got here without raising, the no-op contract holds.


# ---------------------------------------------------------------------------
# 3. AsyncWorkflowRunner publishes terminal JobProgress frames.
# ---------------------------------------------------------------------------


class _AlwaysNoneResult:
    def scalar_one_or_none(self):
        return None


class _RowCaptureSession:
    """Session used by the runner's `_mark_completed`/`_mark_failed` — needs
    to hand back the SAME row instance across calls so the runner's second
    query (inside `_mark_*`) sees progress fields already set by an earlier
    `report_progress` call in the same fake row.
    """

    def __init__(self, row):
        self.row = row

    async def execute(self, stmt):
        return FakeResult(self.row)

    async def commit(self):
        pass

    async def rollback(self):
        pass


@async_test
async def test_runner_publishes_completed_terminal_frame(fake_redis):
    row = FakeJobRow(id=7, workflow_name="demo.workflow")
    row.progress_done = 3
    row.progress_total = 3
    row.progress_note = "Імпорт завершено"
    row.input_payload = {"company_id": "14"}

    async def get_session():
        yield _RowCaptureSession(row)

    wf = DemoWorkflow()
    wf.configure(redis_url="redis://fake:6379")

    runner = AsyncWorkflowRunner(
        workflows={"demo.workflow": wf}, get_session=get_session, job_model=FakeJobModel
    )

    await runner._mark_completed(job_id=7, result={"ok": True}, wf=wf)

    assert len(fake_redis.published) == 1
    channel, payload = fake_redis.published[0]
    assert channel == "job.progress.company:14"
    assert '"status": "completed"' in payload or '"status":"completed"' in payload
    assert '"done": 3' in payload or '"done":3' in payload
    assert '"note": "\\u0406\\u043c\\u043f\\u043e\\u0440\\u0442' in payload or "завершено" in payload


@async_test
async def test_runner_publishes_failed_terminal_frame(fake_redis):
    row = FakeJobRow(id=8, workflow_name="demo.workflow")
    row.input_payload = {"company_id": "14"}

    async def get_session():
        yield _RowCaptureSession(row)

    wf = DemoWorkflow()
    wf.configure(redis_url="redis://fake:6379")

    runner = AsyncWorkflowRunner(
        workflows={"demo.workflow": wf}, get_session=get_session, job_model=FakeJobModel
    )

    await runner._mark_failed(
        job_id=8, error="boom", error_kind="exception", wf=wf
    )

    assert len(fake_redis.published) == 1
    _, payload = fake_redis.published[0]
    assert '"status": "failed"' in payload or '"status":"failed"' in payload


@async_test
async def test_runner_terminal_frame_noop_without_redis():
    """No `_redis_url` on the workflow → terminal publish is a silent no-op
    (never touches redis, never raises)."""
    row = FakeJobRow(id=9)

    async def get_session():
        yield _RowCaptureSession(row)

    wf = DemoWorkflow()  # configure() never called → _redis_url stays None

    runner = AsyncWorkflowRunner(
        workflows={"demo.workflow": wf}, get_session=get_session, job_model=FakeJobModel
    )
    # Must not raise even though redis.asyncio isn't monkeypatched here.
    await runner._mark_completed(job_id=9, result={"ok": True}, wf=wf)


# ---------------------------------------------------------------------------
# 4. current_job_id contextvar isolation (the mechanism report_progress relies on).
# ---------------------------------------------------------------------------


@async_test
async def test_current_job_id_contextvar_default_and_scoping():
    assert current_job_id.get() is None
    token = current_job_id.set(123)
    try:
        assert current_job_id.get() == 123
    finally:
        current_job_id.reset(token)
    assert current_job_id.get() is None


# ---------------------------------------------------------------------------
# 5. JobProgressSubscription schema is valid.
# ---------------------------------------------------------------------------


def test_job_progress_subscription_schema_valid():
    # backend/shared is a plain (non-package-installed) directory imported
    # via sys.path in every service's container (PYTHONPATH=/app includes
    # backend/); replicate that here relative to this repo checkout.
    shared_dir = Path(__file__).resolve().parents[2] / "shared"
    if not shared_dir.is_dir():
        pytest.skip(f"host monorepo shared/ not present at {shared_dir}")
    sys.path.insert(0, str(shared_dir.parent))
    try:
        from shared.job_progress import JobProgressData, JobProgressSubscription
    finally:
        sys.path.remove(str(shared_dir.parent))

    schema_def = JobProgressSubscription.get_schema_def()
    assert schema_def["entity"] == "JobProgress"
    assert schema_def["channels"] == ["job.progress"]
    assert schema_def["access"]["tenant_strategy"] == "direct"
    assert schema_def["access"]["tenant_field"] == "company_id"
    assert set(schema_def["filters"].keys()) == {
        "job_id", "company_id", "workflow_name", "status",
    }

    # Round-trips a real payload shape.
    payload = JobProgressData(
        job_id=1, workflow_name="import_statement_file", company_id="14",
        status="running", done=1, total=4, note="Файл збережено",
    )
    assert payload.model_dump()["status"] == "running"

    # Channel helper mirrors ReceiptDraftedSubscription's convention.
    assert JobProgressSubscription.get_channel({"company_id__eq": "14"}) == (
        "job.progress.company:14"
    )
    assert JobProgressSubscription.get_channel({}) == "job.progress"

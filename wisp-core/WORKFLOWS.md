# Supergraph Workflows & Signals

Business logic engine for microservices. Workflows run locally in the owning service (one DB transaction), cross-service communication happens via Redis pub/sub signals. Long-running workflows can additionally be enqueued via `?async=true` for fire-and-forget execution.

## Architecture

```
Client → Gateway → POST /workflow/{service}/{name}[?async=true]
                        │
                        ▼
              Service (owns workflow)
              ┌─────────────────────────────────────────────┐
              │ Sync path (default):                        │
              │   Workflow.run() inline → block, return     │
              │                                             │
              │ Async path (?async=true):                   │
              │   1. insert WorkflowJob(status=PENDING)     │
              │   2. return 202 + job_id  ← <100ms          │
              │   3. AsyncWorkflowRunner (background task)  │
              │      picks PENDING → RUNNING → COMPLETED    │
              │                                             │
              │ Workflow.run() (either path):               │
              │  ├─ query (local)   │  ← single DB tx       │
              │  ├─ create (local)  │                       │
              │  ├─ batch_create    │                       │
              │  ├─ commit          │                       │
              │  └─ emit (Redis)  ──┼──→ Redis pub/sub      │
              └─────────────────────────────────────────────┘
                                              │
                                              ▼
                                    Other Service (subscriber)
                                    ┌─────────────────────┐
                                    │ @on_event handler    │
                                    │  ├─ create (local)   │
                                    │  └─ commit           │
                                    └─────────────────────┘
```

**Why not gateway orchestration?** Performance. A billing accrual for 200 apartments would be 3000+ HTTP round-trips through gateway. Running locally: single DB transaction, ~200ms.

**Why async execution?** For long-running workflows (monthly accrual on 2000+ contracts ≈ 2 minutes, period close, country pack apply) the HTTP request would time out at the gateway. `?async=true` returns a `job_id` immediately and the caller polls `GET /workflow/{svc}/jobs/{id}` until `status=COMPLETED`.

## Quick Start

### 1. Create a Workflow

```python
# services/billing/workflows/monthly_accrual.py
from supergraph.workflows import Workflow
from models import PersonalAccount, PaymentNotice, PricingRule, AccrualRun

class MonthlyAccrualWorkflow(Workflow):
    name = "monthly_accrual"
    description = "Monthly billing for all personal accounts"

    async def execute(self, input, session):
        company_id = input["company_id"]
        year = input["period_year"]
        month = input["period_month"]

        # 1. Query local data (single DB, no HTTP)
        accounts = await self.query(session, PersonalAccount,
            company_id=company_id, status="ACTIVE")

        # 2. Business logic
        for account in accounts:
            rule = await self.query_one(session, PricingRule,
                product_id=account.product_id)
            if not rule:
                continue

            # 3. Create records (batched, one transaction)
            notice = await self.create(session, PaymentNotice,
                company_id=company_id,
                personal_account_id=account.id,
                total_accrued=float(rule.amount),
                # ...
            )

        # 4. Cross-service event (published AFTER commit)
        await self.emit("billing.accrual.completed", {
            "company_id": company_id,
            "total_amount": total,
        })

        return {"processed": len(accounts)}
```

### 2. Register in Service

```python
# services/billing/main.py
from supergraph.service import create_service_app

app = create_service_app("billing", workflows_package="workflows")
```

That's it. Framework auto-discovers all `Workflow` subclasses in the `workflows/` package.

### 3. Call via Gateway

```bash
# Sync — blocks until completion (use for workflows < gateway timeout)
POST /workflow/billing/monthly_accrual
{"input": {"company_id": "1", "period_year": 2026, "period_month": 3}}

# Async — returns 202 + job_id in <100ms (use for long-running workflows)
POST /workflow/billing/monthly_accrual?async=true&initiated_by=user:42
{"input": {"company_id": "1", "period_year": 2026, "period_month": 3}}
  → 202 {"id": 7, "status": "PENDING", ...}

# Poll for result
GET /workflow/billing/jobs/7
  → {"id": 7, "status": "COMPLETED", "result": {...}, "completed_at": "..."}

# List all workflows across all services
GET /workflows
```

To enable async on a service, see [§ Async Execution](#async-execution) below.

### 4. Subscribe to Events (Signals)

```python
# services/accounting/signals/on_accrual_completed.py
from supergraph.signals import on_event
from models import JournalEntry, JournalLine

@on_event("billing.accrual.completed")
async def create_journal_entries(data: dict, session):
    """Auto-create accounting entries when billing completes accrual."""
    je = JournalEntry(
        company_id=data["company_id"],
        description=f"Accrual for {data['period']}",
        status="POSTED",
    )
    session.add(je)
    # ... add journal lines
```

```python
# services/accounting/main.py
app = create_service_app("accounting", signals_modules=["signals"])
```

---

## Workflow Base Class API

### `Workflow`

Subclass and override `execute()`.

```python
class MyWorkflow(Workflow):
    name = "my_workflow"           # URL-safe name (required)
    description = "What it does"   # Shown in GET /workflows

    async def execute(self, input: dict, session: AsyncSession) -> dict:
        # Your business logic here
        # session is uncommitted — framework handles commit/rollback
        return {"result": "data"}
```

### DB Helpers

All operations use the **same session** (single transaction):

| Method | Description |
|--------|-------------|
| `await self.query(session, Model, **filters)` | Query records. Returns `list[Model]` |
| `await self.query_one(session, Model, **filters)` | Single record or `None` |
| `await self.count(session, Model, **filters)` | Count matching records |
| `await self.create(session, Model, **data)` | Create one record (flush, not commit) |
| `await self.batch_create(session, Model, items)` | Create multiple records |
| `await self.update_where(session, Model, filters, **data)` | Update matching records |

**Filters** support simple `field=value` and `field=[list]` (IN query):

```python
# Simple equality
accounts = await self.query(session, Account, status="ACTIVE")

# IN query
items = await self.query(session, Item, id=[1, 2, 3])
```

### Events

```python
await self.emit("channel.name", {"key": "value"})
```

Events are **queued** during execution and **published after successful commit**. If the workflow fails and rolls back, events are NOT published. This prevents other services from reacting to data that doesn't exist.

### Transaction Management

`Workflow.run()` wraps `execute()` in a transaction:

```
run()
  ├─ execute()          ← your code
  ├─ session.commit()   ← auto
  ├─ publish events     ← only after commit
  └─ return result
     OR
  ├─ session.rollback() ← on any exception
  └─ return error
```

You never call `commit()` or `rollback()` yourself.

---

## Async Execution

Long-running workflows (monthly accrual on 2000+ contracts ≈ 2 minutes, period close, country pack apply, mass data import) hit the gateway HTTP timeout when called synchronously. The framework provides a Celery-style background-execution layer so the caller gets a `job_id` instantly and polls for results.

```
POST /workflows/monthly_accrual?async=true       # ← any workflow, no code changes
  ↓ HTTP 202 in <100ms
{id: 7, status: "PENDING", ...}
  ↓ AsyncWorkflowRunner picks up (poll every 1s)
status: RUNNING
  ↓ Workflow.run() executes
status: COMPLETED  + result JSON
```

Caller decides per-request whether to run sync (default) or async — same workflow, same input. No `is_async` flag on the workflow class.

### Enable on a Service (5 steps)

#### 1. Declare a `WorkflowJob` model

Each service owns its own jobs table (service-local DB, just like every other entity):

```python
# services/myservice/models/models_workflow_jobs.py
from settings.db.db_config import Base
from supergraph.workflows import WorkflowJobMixin

class WorkflowJob(WorkflowJobMixin, Base):
    __tablename__ = "workflow_jobs"
```

`WorkflowJobMixin` brings columns: `id`, `workflow_name`, `status` (PENDING/RUNNING/COMPLETED/FAILED), `input_payload: JSON`, `result: JSON`, `error`, `error_kind`, `error_details: JSON`, `created_at`, `updated_at`, `started_at`, `completed_at`, `created_by`.

#### 2. Migration

```python
# alembic versions/00XX_workflow_jobs.py
def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS workflow_jobs (
            id SERIAL PRIMARY KEY,
            workflow_name VARCHAR(128) NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'PENDING',
            input_payload JSON,
            result JSON,
            error TEXT,
            error_kind VARCHAR(32),
            error_details JSON,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            completed_at TIMESTAMP,
            created_by VARCHAR(64),
            is_active BOOLEAN DEFAULT TRUE,
            CONSTRAINT workflow_jobs_status_check
                CHECK (status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED'))
        );
        CREATE INDEX IF NOT EXISTS ix_workflow_jobs_status_created
            ON workflow_jobs (status, created_at);
        CREATE INDEX IF NOT EXISTS ix_workflow_jobs_workflow_name
            ON workflow_jobs (workflow_name);
    """)
```

The composite `(status, created_at)` index is what the polling loop scans every second — keep it.

#### 3. Register a ViewSet (optional but recommended)

Exposes `WorkflowJob` through supergraph `/query`, so any frontend can list jobs without a custom endpoint:

```python
# services/myservice/views/__init__.py
class WorkflowJobViewSet(ModelViewSet):
    model = WorkflowJob
    service = "myservice"
    fields_exclude = ["created_at", "updated_at"]

VIEWSETS = [..., WorkflowJobViewSet]
```

#### 4. Wire into `create_service_app`

```python
# services/myservice/main.py
from models import WorkflowJob

app = create_service_app(
    "myservice",
    workflows_package="workflows",
    workflow_jobs_model=WorkflowJob,    # ← enables async
    signals_modules=["signals"],
)
```

That single kwarg adds:
- `?async=true` query param to `POST /workflows/{name}`
- `GET /workflows/jobs/{id}` endpoint
- A background `AsyncWorkflowRunner` started in the FastAPI lifespan

Workflows themselves require zero changes — the same `execute()` method runs in both sync and async paths.

#### 5. Use it

```bash
# Enqueue
curl -X POST 'http://gateway:8000/workflow/myservice/long_running_workflow?async=true&initiated_by=user:42' \
     -H 'Content-Type: application/json' \
     -d '{"input": {...}}'
# → 202 Accepted
# → {"id": 7, "status": "PENDING", "workflow_name": "long_running_workflow", ...}

# Poll
curl http://gateway:8000/workflow/myservice/jobs/7
# → {"id": 7, "status": "RUNNING", "started_at": "...", ...}
# (later)
# → {"id": 7, "status": "COMPLETED", "result": {...}, "completed_at": "..."}
```

### Job Lifecycle

```
caller hits ?async=true
  │
  ▼
WorkflowJob(status=PENDING)   ← inserted synchronously, returned 202
  │
  ▼ AsyncWorkflowRunner polls (≤1s latency)
WorkflowJob(status=RUNNING, started_at=now)
  │
  ▼ Workflow.run() executes (single DB tx, like sync path)
  │
  ├─ on success → status=COMPLETED, result=WorkflowResult.data
  └─ on failure → status=FAILED, error+error_kind+error_details set
```

Status transitions are atomic. The runner never holds two states simultaneously.

### Input Validation

Input is validated **synchronously, before enqueueing**. A `WorkflowJob` row is created only after `input_schema` passes:

```bash
POST /workflows/monthly_accrual?async=true
{"input": {"company_id": "", "period_year": 9999}}
# → 422 Unprocessable Entity (pydantic errors)
# No WorkflowJob row is created.
```

This means a caller knows about bad input immediately, without orphaned `PENDING` rows or polling to discover a validation failure.

### AsyncWorkflowRunner Behavior

A single `asyncio.Task` runs inside the service container. It:

1. **Polls** `SELECT * FROM workflow_jobs WHERE status='PENDING' ORDER BY created_at ASC LIMIT 1` every 1 second.
2. **Claims** the job atomically: `UPDATE … SET status='RUNNING', started_at=NOW()`.
3. **Executes** `Workflow.run(input_payload, fresh_session)` — independent session, not the polling session.
4. **Writes** `status=COMPLETED|FAILED` + `result`/`error` in a third session.

It is sequential (one job at a time per service). Throughput is bounded by the workflow itself, not the runner — fine for MVP scale (monthly cron jobs, period close, etc.). When horizontal scale is needed, add `SELECT FOR UPDATE SKIP LOCKED` in `_claim_next_pending` without changing the caller-side API.

### Crash Recovery

When the service container restarts, jobs whose `status=RUNNING` with `updated_at` older than 15 minutes are automatically marked `FAILED` with `error_kind="orphaned"`, `error="container_restart_recovery"`. This runs once on startup before the polling loop begins.

The 15-minute threshold is the maximum tolerable in-flight duration. For workflows that legitimately run longer, periodically `await session.execute(update(WorkflowJob).values(updated_at=now()))` inside `execute()` to keep the heartbeat fresh — or raise the threshold by patching `STALE_RUNNING_TIMEOUT` in `supergraph.workflows.async_runner`.

### Querying Jobs

`WorkflowJob` is a normal supergraph entity once registered in a ViewSet. You can query it like anything else:

```bash
POST /query
{
  "WorkflowJob": {
    "fields": ["id", "workflow_name", "status", "created_at", "result"],
    "filters": {
      "workflow_name": "monthly_accrual",
      "status__in": ["RUNNING", "PENDING"]
    },
    "ordering": [{"field": "created_at", "direction": "desc"}],
    "limit": 20
  }
}
```

This is how a UI typically shows a "running jobs" panel.

### Limitations (intentional, MVP)

- **No retry with exponential backoff.** A failed job stays `FAILED` — manual re-enqueue via a new `POST ?async=true`.
- **No progress reporting** (`workflow.update_progress(50, 100)`). All-or-nothing only.
- **Sequential.** One job at a time per service. Use multiple service replicas + `SKIP LOCKED` claim for parallelism.
- **No cron scheduler** baked in. Scheduling is a separate concern (host cron, k8s CronJob, etc.) — supergraph only provides the execution primitive.

---

## Signals API

### `@on_event(channel)`

Register a handler for Redis pub/sub events:

```python
from supergraph.signals import on_event

@on_event("billing.accrual.completed")
async def handle(data: dict, session: AsyncSession):
    # data = event payload from emit()
    # session = fresh DB session (auto-committed on success)
    pass
```

Each handler runs in its own transaction. Errors in one handler don't affect others.

### Registration

```python
# services/myservice/main.py
app = create_service_app("myservice", signals_modules=["signals"])
```

`signals_modules` is a list of Python module names to import. Importing triggers `@on_event` registration. The framework auto-starts a Redis listener on startup.

### Event Naming Convention

```
{service}.{entity}.{action}

billing.accrual.completed
billing.payment.distributed
payroll.payroll.calculated
reactor.order.consumed
accounting.period.closed
```

---

## Existing Workflows

| Service | Workflow | Trigger | What it does |
|---------|----------|---------|-------------|
| billing | `monthly_accrual` | Manual | PersonalAccount → PricingRule → PaymentNotice + Balance |
| billing | `payment_distribution` | Manual | Distribute payment FIFO across unpaid notices |
| payroll | `payroll_calculation` | Manual | WorkLogs → Payroll + Items + PDFO/VZ/ESV taxes |
| payroll | `tax_report` | Manual | Aggregate payrolls → quarterly 1DF report |
| accounting | `period_closing` | Manual | Depreciation → recalc balances → close period |
| accounting | `cash_day_close` | Manual | Aggregate cash orders → CashBook entry |
| reactor | `order_consume` | Manual | Recipe → consume ingredients → waste/byproducts |

## Existing Signal Handlers

| Service | Channel | What it does |
|---------|---------|-------------|
| accounting | `billing.accrual.completed` | Create JournalEntry + Lines (Dt 361 Ct 703) |
| wherehouse | `reactor.order.consumed` | StockDocument consumption + byproduct receipt → update StockBalance |

---

## File Structure

```
services/myservice/
  main.py                    # create_service_app(..., workflows_package="workflows",
                             #                      workflow_jobs_model=WorkflowJob)
  workflows/
    __init__.py
    my_workflow.py            # class MyWorkflow(Workflow): ...
  signals/
    __init__.py               # from . import on_something
    on_something.py           # @on_event("channel") async def handler(...): ...
  models/
    models_workflow_jobs.py   # class WorkflowJob(WorkflowJobMixin, Base): ...   ← optional
    migrations/versions/
      00XX_workflow_jobs.py   # create workflow_jobs table                       ← optional
```

The `WorkflowJob` model + migration are only needed if you want async execution (`?async=true`). Without them the service still supports sync workflows.

Framework files in supergraph:

```
supergraph/src/supergraph/
  workflows/
    __init__.py               # exports: Workflow, WorkflowResult,
                              #          WorkflowJobMixin, AsyncWorkflowRunner,
                              #          JOB_STATUS_* constants
    base.py                   # Workflow base class with DB helpers + emit
    router.py                 # FastAPI /workflows/ endpoints (sync + async)
    discovery.py              # Auto-discover Workflow subclasses
    async_runner.py           # WorkflowJobMixin + AsyncWorkflowRunner
  signals/
    __init__.py               # exports: on_event, SignalListener
    decorator.py              # @on_event registry
    listener.py               # Redis pub/sub listener + dispatch
```

---

## Testing Workflows

Workflows are tested via gateway integration tests:

```python
from helpers import run_workflow, query_entity

def test_monthly_accrual(client):
    # Setup: create company, accounts, pricing...

    # Execute workflow
    result = run_workflow(client, "billing", "monthly_accrual", {
        "company_id": company_id,
        "period_year": 2026,
        "period_month": 3,
    })
    assert result["success"]
    assert result["data"]["processed"] == 5

    # Verify side effects
    notices = query_entity(client, "PaymentNotice", {
        "fields": ["id", "status"],
        "filters": {"company_id": company_id},
    })
    assert len(notices) == 5
```

For signal testing, add `time.sleep(5)` after workflow execution to allow async Redis events to propagate:

```python
def test_byproduct_on_stock(client):
    # Run reactor workflow...
    time.sleep(5)  # wait for signal

    # Verify wherehouse received event and updated stock
    balances = query_entity(client, "StockBalance", {
        "fields": ["physical_qty"],
        "filters": {"item_id": byproduct_item_id},
    })
    assert float(balances[0]["physical_qty"]) >= 200
```

For async workflow testing, poll the job until terminal status. A helper makes tests readable:

```python
import time

def wait_for_job(client, service, job_id, *, timeout=300, interval=2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/workflow/{service}/jobs/{job_id}")
        r.raise_for_status()
        body = r.json()
        if body["status"] in ("COMPLETED", "FAILED"):
            return body
        time.sleep(interval)
    raise AssertionError(f"Job {job_id} did not finish in {timeout}s")


def test_monthly_accrual_async(client):
    # Enqueue
    r = client.post(
        "/workflow/billing/monthly_accrual?async=true",
        json={"input": {"company_id": "31", "period_year": 2026, "period_month": 5, "dry_run": True}},
    )
    assert r.status_code == 202
    job = r.json()
    assert job["status"] == "PENDING"

    # Wait
    job = wait_for_job(client, "billing", job["id"])
    assert job["status"] == "COMPLETED"
    assert job["result"]["total_amount"] == 329836.50
```

---

## Design Principles

1. **Workflow owns its data.** A workflow runs in the service that has most of the models it needs. No cross-service DB access.

2. **Events are fire-and-forget.** If a signal handler fails, the originating workflow has already committed successfully. Eventual consistency, not distributed transactions.

3. **Events publish AFTER commit.** No phantom events for rolled-back data.

4. **Each handler = own transaction.** Failure isolation. One broken handler doesn't break others.

5. **No JSON orchestration.** Workflows are Python code, not JSON DAGs. Debuggable with stack traces, testable with pytest, refactorable with IDE.

6. **Async is a caller decision, not a workflow attribute.** The same workflow runs sync (block until done) or async (enqueue + poll) based on `?async=true` in the request. Workflow code is identical in both paths — the runner just calls `Workflow.run()` from a different surface.

7. **Each service owns its own jobs.** `WorkflowJob` is a service-local entity, not a framework-wide table. Billing jobs live in `billing_db.workflow_jobs`; accounting jobs in `accounting_db.workflow_jobs`. This matches how every other entity is scoped and keeps blast radius small.

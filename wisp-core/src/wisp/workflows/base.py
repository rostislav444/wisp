"""
Workflow base class for service-local business logic execution.

Workflows execute within a single DB transaction for atomicity.
Cross-service communication happens via Redis events (self.emit).

Usage:
    class MonthlyAccrual(Workflow):
        name = "monthly_accrual"
        description = "Щомісячне нарахування за послуги"

        # Optional: Pydantic schemas give per-workflow typed input/output,
        # per-field validation (FastAPI returns 422 on bad input), and
        # JSON Schema export for frontend code generation.
        input_schema = MonthlyAccrualInput
        output_schema = MonthlyAccrualOutput

        async def execute(self, input, session):
            # `input` is a MonthlyAccrualInput instance when input_schema is set,
            # or a plain dict otherwise (legacy behaviour).
            contracts = await self.query(session, Contract,
                company_id=input.company_id, status="ACTIVE")
            for contract in contracts:
                await self.create(session, Transaction, ...)
            await self.emit("accrual.completed", {"company_id": ...})
            # Return a MonthlyAccrualOutput instance (or a dict assignable to it).
            return MonthlyAccrualOutput(processed=len(contracts))
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Callable, Optional, Type, TypeVar, Union

from pydantic import BaseModel, ValidationError
from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from ..viewsets.base import is_workflow_update_forbidden

logger = logging.getLogger(__name__)

ModelT = TypeVar("ModelT", bound=DeclarativeBase)


class WorkflowValidationError(Exception):
    """Input or output failed Pydantic validation.

    Raised from Workflow.run() before/after execute() when a schema is
    declared. The router converts this into HTTP 422 with field-level
    errors; direct callers get the original pydantic.ValidationError
    wrapped as the exception's `.pydantic_error` attribute.
    """

    def __init__(self, message: str, pydantic_error: ValidationError, kind: str):
        super().__init__(message)
        self.pydantic_error = pydantic_error
        self.kind = kind  # "input" or "output"


class WorkflowResult(BaseModel):
    """Result of workflow execution.

    🔑 `error_kind` розрізняє ВІДМОВУ і ПОЛОМКУ — це різні події, і плутати їх
    не можна:

        "refused"           — бізнес-правило сказало «ні»: строк уже закритий,
                              посилання протухло, форму не заповнено. Очікувана
                              відповідь системи, НЕ баг. Показувати людині.
        "exception"         — воркфлоу впав: невірна сигнатура, неіснуючий
                              ключ, впала БД. Це БАГ, і його має бути видно.
        "validation_input"  — вхід не пройшов схему (HTTP 422).
        "validation_output" — вихід не пройшов схему ПІСЛЯ коміту.

    🪤 Доти обидва перші лягали в `"exception"`, і наслідок був не
    косметичний: у логах кожне «не знайдено» друкувало повний стек, тож
    СПРАВЖНЄ падіння в них тонуло, а зовні все віддавало 200 — жоден монітор
    не міг побачити, що сервіс ламається. Саме тому баг у `_period_type`
    (невірна арність) прожив до першого живого кліку.
    """
    success: bool
    data: Optional[Any] = None
    error: Optional[str] = None
    error_kind: Optional[str] = None
    error_details: Optional[Any] = None  # pydantic error list or string
    events_emitted: list[str] = []


@contextmanager
def _operation_from(operation_uuid, workflow_name: str):
    """Восстановить контекст операции из явно переданного идентификатора.

    🔑 Мягкий импорт: `supergraph` — фреймворк и НЕ обязан зависеть от
       прикладного `shared.operations`. Нет журнала — воркфлоу работает как
       раньше, просто без связи шагов.

    🪤 `operation_scope` присоединяется к уже открытой операции, если она есть,
       и не создаёт вторую цепочку — вложенный вызов не рвёт атомарность.
    """
    if not operation_uuid:
        yield None
        return
    try:
        from shared.operations.context import open_operation, operation_scope
    except Exception:  # noqa: BLE001 — журнал не подключён, это законно
        yield None
        return
    try:
        ctx = open_operation(
            kind=f"workflow.{workflow_name}",
            title=workflow_name,
            source="workflow",
            operation_uuid=operation_uuid,
        )
    except (ValueError, TypeError):
        # Битый идентификатор не должен ронять бизнес-действие: журнал —
        # вспомогательный контур, а не условие выполнения.
        logger.warning("workflow '%s': битый _operation_id=%r — журнал пропущен",
                       workflow_name, operation_uuid)
        yield None
        return
    with operation_scope(ctx) as scope:
        yield scope


class Workflow:
    """
    Base class for service-local workflows.

    Subclass and override `execute()` with your business logic.
    All DB operations run in one transaction — commit on success, rollback on error.

    Optional typing (recommended for anything an external caller triggers):

        class MyWorkflow(Workflow):
            name = "domain.action"
            description = "..."
            input_schema = MyInputModel    # Pydantic BaseModel
            output_schema = MyOutputModel  # Pydantic BaseModel

            async def execute(self, input: MyInputModel, session) -> MyOutputModel:
                ...

    With schemas declared:
      - `run()` validates the raw dict into `input_schema` and passes the
        model to `execute()`. A ValidationError becomes
        WorkflowResult(success=False, error_kind="validation_input", ...).
      - The return value of `execute()` is coerced into `output_schema`
        (accepts a BaseModel instance, a dict, or anything BaseModel can
        accept). Output validation errors are reported as
        error_kind="validation_output".

    Without schemas, behaviour is unchanged: `input` is the raw dict, the
    return value is stored in WorkflowResult.data as-is.
    """

    name: str = ""
    description: str = ""

    # Optional Pydantic schemas. When set, the framework validates
    # input before execute() and output after. When left None, the
    # legacy dict-in / dict-out behaviour is preserved.
    input_schema: Optional[Type[BaseModel]] = None
    output_schema: Optional[Type[BaseModel]] = None

    def __init__(self):
        self._emitted_events: list[str] = []
        self._redis_url: Optional[str] = None
        # WS-2: набивается `_mount_workflows` (service/app.py) ПІСЛЯ
        # discovery, коли вже відомі job_model/get_session — потрібні
        # `report_progress()` для короткої транзакції в WorkflowJob.
        self._job_model: Optional[type] = None
        self._get_session: Optional[Callable] = None
        # Monolith-only: яка папка сервіса цей workflow "належить" —
        # `AsyncWorkflowRunner` активує саме її (supergraph.service.
        # monolith_import.activate) перед запуском `execute()`, інакше лениві
        # `from models.X import Y` усередині workflow резолвляться в
        # ЧУЖИЙ (або жоден) активний сервіс. У distributed — не використовується.
        self._service_name: Optional[str] = None

    def configure(
        self,
        redis_url: Optional[str] = None,
        job_model: Optional[type] = None,
        get_session: Optional[Callable] = None,
        service_name: Optional[str] = None,
    ):
        """Called by framework during registration."""
        self._redis_url = redis_url
        if job_model is not None:
            self._job_model = job_model
        if get_session is not None:
            self._get_session = get_session
        if service_name is not None:
            self._service_name = service_name

    # ─── Override this ────────────────────────────────────────────

    async def execute(
        self,
        input: Union[BaseModel, dict[str, Any]],
        session: AsyncSession,
    ) -> Union[BaseModel, dict[str, Any]]:
        """
        Implement business logic here.

        Args:
            input: When `input_schema` is declared, this is an instance of
                that Pydantic model (already validated). Otherwise it's the
                raw `dict[str, Any]` from the request body.
            session: SQLAlchemy async session (uncommitted — framework commits).

        Returns:
            When `output_schema` is declared, return an instance of that
            Pydantic model OR a dict that passes its validation. Otherwise
            return a dict with results (stored as-is in WorkflowResult.data).
        """
        raise NotImplementedError

    # ─── Entry point (called by router) ───────────────────────────

    async def run(
        self,
        input: Union[BaseModel, dict[str, Any]],
        session: AsyncSession,
    ) -> WorkflowResult:
        """Execute workflow with input/output validation + transaction management."""
        self._emitted_events = []
        self._progress_input = input

        # 🔑 ЖУРНАЛ ОПЕРАЦИЙ (ADR platform/009): идентификатор операции приезжает
        #    ЯВНО, полем `_operation_id` во входе, и здесь снова становится
        #    контекстом.
        #
        # 🪤 Почему явно, а не contextvar. Воркфлоу исполняется ВНЕ контекста
        #    HTTP-запроса: в монолите его запускает `AsyncWorkflowRunner` в
        #    отдельной задаче, в распределённом — вообще другой процесс.
        #    `contextvars` через эту границу не переживают, поэтому шаги,
        #    сделанные воркфлоу, теряли связь с действием пользователя: в
        #    журнале оказывались две несвязанные цепочки вместо одной, и откат
        #    переставал быть атомарным с точки зрения человека.
        #
        # 🪤 Поле СНИМАЕТСЯ со входа до валидации: схемы воркфлоу его не
        #    объявляют, и pydantic отверг бы вызов с «unknown field».
        operation_uuid = None
        if isinstance(input, dict) and "_operation_id" in input:
            operation_uuid = input.get("_operation_id")
            input = {k: v for k, v in input.items() if k != "_operation_id"}

        # 1. Validate / coerce input if a schema is declared.
        validated_input: Union[BaseModel, dict[str, Any]]
        if self.input_schema is not None:
            if isinstance(input, self.input_schema):
                validated_input = input
            else:
                try:
                    validated_input = self.input_schema.model_validate(
                        input if isinstance(input, dict) else dict(input)
                    )
                except ValidationError as e:
                    return WorkflowResult(
                        success=False,
                        error=f"Input validation failed for {self.name}",
                        error_kind="validation_input",
                        error_details=e.errors(),
                    )
        else:
            validated_input = input

        # 2. Execute business logic inside a transaction.
        try:
            with _operation_from(operation_uuid, self.name):
                raw_result = await self.execute(validated_input, session)
            await session.commit()
        except Exception as e:
            await session.rollback()
            # 🔑 ВІДМОВА ≠ ПОЛОМКА. `ValueError` — усталена в цій кодовій базі
            # мова доменної відмови («строк уже закритий», «посилання протухло»,
            # «не заповнено обовʼязкові поля»). Це нормальна відповідь системи,
            # і друкувати на неї стек — означає засипати лог шумом, у якому
            # тоне справжнє падіння.
            #
            # 🪤 `pydantic.ValidationError` — теж підклас `ValueError`, але це
            # НЕ відмова: якщо схема впала всередині `execute`, це наш баг.
            if isinstance(e, ValueError) and not isinstance(e, ValidationError):
                logger.warning("Workflow '%s' refused: %s", self.name, e)
                return WorkflowResult(
                    success=False,
                    error=str(e),
                    error_kind="refused",
                )
            logger.exception("Workflow '%s' CRASHED: %s", self.name, e)
            return WorkflowResult(
                success=False,
                error=str(e),
                error_kind="exception",
            )

        # 3. Validate / coerce output if a schema is declared.
        if self.output_schema is not None:
            try:
                if isinstance(raw_result, self.output_schema):
                    validated_output = raw_result
                elif isinstance(raw_result, BaseModel):
                    validated_output = self.output_schema.model_validate(
                        raw_result.model_dump()
                    )
                else:
                    validated_output = self.output_schema.model_validate(raw_result)
            except ValidationError as e:
                # DB already committed — report validation failure but
                # don't pretend the workflow rolled back.
                logger.error(
                    "Workflow '%s' output failed validation after commit: %s",
                    self.name, e,
                )
                return WorkflowResult(
                    success=False,
                    error=f"Output validation failed for {self.name}",
                    error_kind="validation_output",
                    error_details=e.errors(),
                    events_emitted=self._emitted_events,
                )
            data_payload = validated_output.model_dump(mode="json")
        else:
            data_payload = raw_result

        # 4. Publish events AFTER successful commit (only on success path).
        for channel, data in self._pending_events:
            await self._publish(channel, data)

        return WorkflowResult(
            success=True,
            data=data_payload,
            events_emitted=self._emitted_events,
        )

    # ─── DB helpers ───────────────────────────────────────────────

    async def query(
        self,
        session: AsyncSession,
        model: Type[ModelT],
        limit: Optional[int] = None,
        **filters,
    ) -> list[ModelT]:
        """Query records with simple field=value filters."""
        stmt = select(model)
        for field, value in filters.items():
            column = getattr(model, field, None)
            if column is not None:
                if isinstance(value, (list, tuple)):
                    stmt = stmt.where(column.in_(value))
                else:
                    stmt = stmt.where(column == value)
        if limit:
            stmt = stmt.limit(limit)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def query_one(
        self,
        session: AsyncSession,
        model: Type[ModelT],
        **filters,
    ) -> Optional[ModelT]:
        """Query single record, return None if not found."""
        rows = await self.query(session, model, limit=1, **filters)
        return rows[0] if rows else None

    async def count(
        self,
        session: AsyncSession,
        model: Type[ModelT],
        **filters,
    ) -> int:
        """Count records matching filters."""
        stmt = select(func.count()).select_from(model)
        for field, value in filters.items():
            column = getattr(model, field, None)
            if column is not None:
                stmt = stmt.where(column == value)
        result = await session.execute(stmt)
        return result.scalar() or 0

    async def create(
        self,
        session: AsyncSession,
        model: Type[ModelT],
        **data,
    ) -> ModelT:
        """Create a single record (added to session, not committed)."""
        instance = model(**data)
        session.add(instance)
        await session.flush()  # get ID without committing
        return instance

    async def batch_create(
        self,
        session: AsyncSession,
        model: Type[ModelT],
        items: list[dict[str, Any]],
    ) -> list[ModelT]:
        """Create multiple records in batch (flush, not commit)."""
        instances = [model(**item) for item in items]
        session.add_all(instances)
        await session.flush()
        return instances

    async def update_where(
        self,
        session: AsyncSession,
        model: Type[ModelT],
        filters: dict[str, Any],
        **data,
    ) -> int:
        """Update records matching filters. Returns affected count.

        🔑 Bulk Core-level `update(model)...values()` — same shape as the
        gateway's `InternalRouter._handle_update`, so it never loads an ORM
        instance and a model's `before_update` mapper event never fires
        (see `supergraph.viewsets.base`'s "Mutation guard registry" banner
        for the full story). Workflow code is a TRUSTED, in-process caller
        — by design this method does NOT consult a ViewSet's
        `mutable_operations`/`protected_fields`/`check_mutation` (those
        gate the untrusted gateway path and would break legitimate
        workflows like `lot_set_status` writing `Lot.status`). It DOES
        consult `workflow_update_forbidden` — a separate, narrower
        declaration for entities where "no direct write, from anyone,
        ever" is a domain invariant (an append-only ledger and its
        projection), not a caller-trust decision. Raises `ValueError`
        (this codebase's convention for a deliberate business-rule
        refusal, not a crash — see `Workflow.run`'s exception handling)
        so the caller gets `WorkflowResult(success=False,
        error_kind="refused")` instead of a silent, legal-looking write.
        """
        if is_workflow_update_forbidden(model):
            raise ValueError(
                f"{model.__name__}: update_where() is forbidden — this entity "
                f"is append-only / read-only by domain invariant, not merely "
                f"restricted for the untrusted gateway path. No direct bulk "
                f"write is legitimate here, even from trusted workflow code; "
                f"the only allowed writer is the domain's own in-process "
                f"posting logic."
            )
        stmt = update(model)
        for field, value in filters.items():
            column = getattr(model, field, None)
            if column is not None:
                stmt = stmt.where(column == value)
        stmt = stmt.values(**data)
        result = await session.execute(stmt)
        return result.rowcount

    # ─── Cross-service events ─────────────────────────────────────

    @property
    def _pending_events(self) -> list[tuple[str, dict]]:
        """Events queued for after-commit publishing."""
        if not hasattr(self, "_event_queue"):
            self._event_queue: list[tuple[str, dict]] = []
        return self._event_queue

    async def emit(self, event: str, data: dict[str, Any]):
        """
        Queue an event for publishing after commit.

        Events are NOT published immediately — they wait for successful commit.
        This prevents other services from reacting to data that might be rolled back.

        Args:
            event: Event name (e.g. "accrual.completed").
            data: Event payload dict.
        """
        self._pending_events.append((event, data))
        self._emitted_events.append(event)

    # ─── WS-2: live progress ───────────────────────────────────────

    async def report_progress(
        self,
        done: int,
        total: Optional[int] = None,
        note: Optional[str] = None,
    ) -> None:
        """Report live progress from inside `execute()`.

        Safe to call unconditionally — it is a no-op (never raises) when:
          - this run isn't happening under an async job (no job_id in
            context — e.g. plain sync `POST /workflows/{name}`), and/or
          - redis isn't configured.

        Behaviour when both preconditions hold:
          (a) updates `progress_done/progress_total/progress_note` on the
              `WorkflowJob` row for the CURRENT job, in its own short
              transaction (mirrors `AsyncWorkflowRunner._mark_completed` —
              never reuses the caller's still-open `execute()` session,
              so a mid-workflow progress write can't be rolled back by a
              later failure in the same workflow run);
          (b) publishes a `JobProgress` frame to redis IMMEDIATELY (not
              queued through `emit()` — progress is only useful live, a
              post-commit-only publish would arrive after the job already
              finished).

        `company_id` is read best-effort off the `input` object/dict this
        run was called with (`run()` stashes it as `self._progress_input`
        before calling `execute()`) — an attribute or dict key named
        `company_id`. Missing on both → `None`, never an error.
        """
        from .async_runner import current_job_id

        job_id = current_job_id.get()
        company_id = _extract_company_id(getattr(self, "_progress_input", None))

        # (a) persist to WorkflowJob row — only possible under a job.
        if job_id is not None and self._job_model is not None and self._get_session is not None:
            try:
                async for session in self._get_session():
                    try:
                        stmt = select(self._job_model).where(self._job_model.id == job_id)
                        row = (await session.execute(stmt)).scalar_one_or_none()
                        if row is not None:
                            row.progress_done = done
                            row.progress_total = total
                            row.progress_note = note
                            await session.commit()
                    except Exception as e:  # noqa: BLE001
                        await session.rollback()
                        logger.warning(
                            f"report_progress: failed to persist for job {job_id}: {e}"
                        )
                    break
            except Exception as e:  # noqa: BLE001
                logger.warning(f"report_progress: session error for job {job_id}: {e}")

        # (b) publish immediately — best-effort, redis optional.
        if not self._redis_url:
            return
        try:
            import json
            import redis.asyncio as aioredis

            frame = {
                "JobProgress": {
                    "job_id": job_id,
                    "service": self._service_name,
                    "workflow_name": self.name,
                    "company_id": company_id,
                    "status": "running",
                    "done": done,
                    "total": total,
                    "note": note,
                }
            }
            client = aioredis.from_url(self._redis_url, decode_responses=True)
            channel = _job_progress_channel(company_id)
            await client.publish(channel, json.dumps(frame, default=str, ensure_ascii=False))
            await client.aclose()
        except Exception as e:  # noqa: BLE001
            # Progress publish is best-effort — must never crash the workflow.
            logger.warning(f"report_progress: publish failed: {e}")

    async def _publish(self, channel: str, data: dict[str, Any]):
        """Actually publish event to Redis using redis.asyncio directly."""
        try:
            import json
            import redis.asyncio as aioredis
            url = self._redis_url or "redis://redis:6379"
            client = aioredis.from_url(url, decode_responses=True)
            payload = json.dumps(data, default=str, ensure_ascii=False)
            count = await client.publish(channel, payload)
            await client.aclose()
            logger.info(f"Published event '{channel}' to {count} subscribers")
        except Exception as e:
            # Event publishing failure should not crash the workflow
            # (the DB transaction already committed successfully)
            logger.error(f"Failed to publish event '{channel}': {e}")

    # ─── Schema introspection ─────────────────────────────────────

    @classmethod
    def to_schema_def(cls) -> dict[str, Any]:
        """Return JSON-serializable description of this workflow.

        Used by the service's /__schema endpoint so gateways and
        code-generators can discover available workflows alongside
        entities.
        """
        info: dict[str, Any] = {
            "name": cls.name,
            "description": cls.description,
        }
        if cls.input_schema is not None:
            info["input_schema"] = cls.input_schema.model_json_schema()
        if cls.output_schema is not None:
            info["output_schema"] = cls.output_schema.model_json_schema()
        return info


def _extract_company_id(source: Any) -> Optional[str]:
    """Best-effort `company_id` extraction off a workflow's `input`.

    `input` is either a Pydantic model (has `.company_id` when the schema
    declares it) or a plain dict (legacy, untyped workflows). Never raises —
    absence just means the JobProgress frame's `company_id` is None (still
    a valid, filterable frame; the client-side `useSubscription` filter on
    company_id simply won't match it, same as any other None field).
    """
    if source is None:
        return None
    if isinstance(source, dict):
        value = source.get("company_id")
    else:
        value = getattr(source, "company_id", None)
    return str(value) if value is not None else None


def _job_progress_channel(company_id: Optional[str]) -> str:
    """Redis channel for a `JobProgress` frame.

    Mirrors the `receipt.drafted[.company:<id>]` convention already used by
    `ReceiptDraftedSubscription` — scoped when we know the tenant, global
    channel name otherwise (still filterable client-side by the WS
    manager's per-connection filters, same as any other subscription).
    """
    if company_id:
        return f"job.progress.company:{company_id}"
    return "job.progress"


__all__ = ["Workflow", "WorkflowResult", "WorkflowValidationError"]

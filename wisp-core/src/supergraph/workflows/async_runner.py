"""
Async workflow execution layer — Celery-style for Supergraph.

Любой `Workflow` можно выполнить в двух режимах:
- **sync** (по умолчанию): `POST /workflows/{name}` блокируется до окончания
- **async**: `POST /workflows/{name}?async=true` сразу возвращает `{job_id, status: "PENDING"}`,
  а исполнение происходит в фоне; результат поллится через `GET /workflows/jobs/{id}`
  или supergraph `/query` к `WorkflowJob` entity.

Каждый микросервис подключает этот функционал минимально:

1. Определяет свою `WorkflowJob` модель, наследуясь от `WorkflowJobMixin`:
   ```python
   from supergraph.workflows import WorkflowJobMixin
   from settings.db.db_config import Base

   class WorkflowJob(WorkflowJobMixin, Base):
       __tablename__ = "workflow_jobs"
   ```
2. Прокидывает её в `create_service_app(workflow_jobs_model=WorkflowJob, ...)`.
3. Создаёт миграцию (см. supergraph/docs/async_workflows.md — пример upgrade()).

`AsyncWorkflowRunner` стартует автоматически в lifespan сервиса и крутит
polling-loop (1 second tick) который выгребает `WorkflowJob.status=PENDING`
и исполняет `Workflow.run()`. Сбойнул контейнер на середине job — при рестарте
runner найдёт RUNNING jobs которым >5min без обновления и пометит FAILED
с `error="container_restart_recovery"` (см. _recover_orphaned_jobs).

NB: для MVP достаточно single-process polling. Когда понадобится horizontal
scale — добавим `SELECT FOR UPDATE SKIP LOCKED` в _claim_next_pending без
изменений в caller-side API.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Optional, Type

from contextvars import ContextVar

from sqlalchemy import Column, Integer, String, Text, DateTime, JSON
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# WS-2: current-job context (для Workflow.report_progress())
# ---------------------------------------------------------------------------
#
# Раннер виконує `Workflow.run()` на СПІЛЬНОМУ (per-service, singleton)
# екземплярі — той самий об'єкт можна дернути одночасно і з sync HTTP-шляху
# (де job_id немає), і з async runner-циклу (де job_id є). Інстанс-атрибут
# тому небезпечний (гонка між паралельними job); contextvar ізольований per
# asyncio-task — саме такий, який runner виставляє ДО виклику `wf.run()` і
# скидає ПІСЛЯ (finally), а report_progress() читає лише всередині execute().
current_job_id: ContextVar[Optional[int]] = ContextVar("current_job_id", default=None)


# ---------------------------------------------------------------------------
# Job lifecycle constants
# ---------------------------------------------------------------------------

JOB_STATUS_PENDING = "PENDING"
JOB_STATUS_RUNNING = "RUNNING"
JOB_STATUS_COMPLETED = "COMPLETED"
JOB_STATUS_FAILED = "FAILED"

# Поллинг runner-а — каждую секунду. Это даёт latency ~1-2s от enqueue до start
# (приемлемо: в Celery default tick ~1s такой же). Понижать без нужды не стоит —
# каждый tick — отдельный SELECT к БД.
POLL_INTERVAL_SECONDS = 1.0

# Если RUNNING job не обновлял `updated_at` более `STALE_RUNNING_TIMEOUT`,
# считаем его orphaned (контейнер падал) и помечаем FAILED при следующем старте.
STALE_RUNNING_TIMEOUT = timedelta(minutes=15)


# ---------------------------------------------------------------------------
# SQLAlchemy mixin
# ---------------------------------------------------------------------------

class WorkflowJobMixin:
    """SQLAlchemy mixin для job tracking. Сервис подмешивает в свою Base.

    Колонки соответствуют паттерну accounting.PeriodClosingRun / billing.AccrualRun:
    - status enum с lifecycle PENDING → RUNNING → COMPLETED|FAILED
    - input_payload / result хранят сериализованные I/O
    - error / error_kind / error_details — структурированный fail-state
    - created_by для аудита (кто запустил)

    Не наследуется от Base напрямую — каждый сервис использует свой declarative
    base (billing.Base, accounting.Base, ...).
    """

    id = Column(Integer, primary_key=True)

    # Какой workflow выполняется (e.g. "monthly_accrual" в billing).
    workflow_name = Column(String(128), nullable=False, index=True)

    # Lifecycle.
    status = Column(String(16), nullable=False, default=JOB_STATUS_PENDING, index=True)

    # I/O.
    input_payload = Column(JSON, nullable=True)
    result = Column(JSON, nullable=True)

    # WS-2: живий прогрес (`Workflow.report_progress()`). Усі три nullable —
    # workflow, що ніколи не звітує прогрес, лишає їх NULL (не 0/""), фронт
    # відрізняє "ще не звітував" від "0 з N зроблено".
    progress_done = Column(Integer, nullable=True)
    progress_total = Column(Integer, nullable=True)
    progress_note = Column(String(255), nullable=True)

    # Error state (когда status=FAILED).
    error = Column(Text, nullable=True)
    error_kind = Column(String(32), nullable=True)
    error_details = Column(JSON, nullable=True)

    # Аудит.
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                         onupdate=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_by = Column(String(64), nullable=True)

    # NB: composite index (status, created_at) для polling-loop задаётся в
    # миграции каждого сервиса (см. supergraph/docs/async_workflows.md).
    # Динамически прицепить Index из mixin'а нельзя — SQLAlchemy создаёт
    # `Column` объекты при наследовании, до того как `__table__` существует.


# ---------------------------------------------------------------------------
# Async runner
# ---------------------------------------------------------------------------

class AsyncWorkflowRunner:
    """Background asyncio task который выгребает PENDING jobs и исполняет их.

    Один runner на сервис. Запускается в lifespan через `create_service_app`,
    когда задан `workflow_jobs_model`. Останавливается в shutdown gracefully —
    текущий job дожимается до конца, новые не подбираются.
    """

    def __init__(
        self,
        workflows: dict[str, Any],
        get_session: Callable,
        job_model: Type,
        poll_interval: float = POLL_INTERVAL_SECONDS,
    ):
        self._workflows = workflows
        self._get_session = get_session
        self._job_model = job_model
        self._poll_interval = poll_interval
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._current_job_id: Optional[int] = None

    async def start(self):
        """Старт polling-loop. Сначала recovery orphaned RUNNING jobs."""
        if not self._workflows:
            logger.info("AsyncWorkflowRunner: no workflows registered, skipping start")
            return

        self._running = True
        try:
            await self._recover_orphaned_jobs()
        except Exception as e:
            logger.exception(f"AsyncWorkflowRunner: orphan recovery failed: {e}")

        self._task = asyncio.create_task(self._loop())
        logger.info(
            f"AsyncWorkflowRunner started: {len(self._workflows)} workflows, "
            f"polling every {self._poll_interval}s"
        )

    async def stop(self):
        """Stop politely: не пытаемся убить текущий job, ждём cleanly."""
        self._running = False
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=30.0)
            except asyncio.TimeoutError:
                logger.warning(
                    "AsyncWorkflowRunner: in-flight job did not finish in 30s, "
                    "cancelling"
                )
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
        logger.info("AsyncWorkflowRunner stopped")

    async def _loop(self):
        """Главный polling loop."""
        while self._running:
            try:
                claimed = await self._claim_and_run_next()
                if not claimed:
                    # Ничего не подобрали — спим. Если job был — сразу следующий tick.
                    await asyncio.sleep(self._poll_interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.exception(f"AsyncWorkflowRunner loop error: {e}")
                await asyncio.sleep(self._poll_interval)

    async def _claim_and_run_next(self) -> bool:
        """Забираем одну PENDING job в RUNNING, исполняем, помечаем result.

        Returns True если был claim (даже если job упал — это всё равно claim),
        False если PENDING jobs не нашлось.
        """
        job_id: Optional[int] = None
        workflow_name: Optional[str] = None
        input_payload: Any = None

        async for session in self._get_session():
            try:
                stmt = (
                    select(self._job_model)
                    .where(self._job_model.status == JOB_STATUS_PENDING)
                    .order_by(self._job_model.created_at.asc())
                    .limit(1)
                )
                result = await session.execute(stmt)
                job = result.scalar_one_or_none()
                if job is None:
                    return False

                # Атомарно переводим в RUNNING. Single-process — без FOR UPDATE.
                job.status = JOB_STATUS_RUNNING
                job.started_at = datetime.utcnow()
                job.updated_at = datetime.utcnow()
                await session.commit()

                job_id = job.id
                workflow_name = job.workflow_name
                input_payload = job.input_payload or {}
            except Exception as e:
                await session.rollback()
                logger.exception(f"AsyncWorkflowRunner: failed to claim job: {e}")
                return False
            break  # async generator yields once

        if job_id is None:
            return False

        self._current_job_id = job_id
        try:
            await self._execute_job(job_id, workflow_name, input_payload)
        finally:
            self._current_job_id = None
        return True

    async def _execute_job(self, job_id: int, workflow_name: str, input_payload: Any):
        """Исполнить workflow и записать результат в job row.

        Каждая фаза (lookup workflow, run, write result) изолирована — ошибка
        не прерывает loop runner-а.
        """
        wf = self._workflows.get(workflow_name)
        if wf is None:
            await self._mark_failed(
                job_id,
                error=f"Workflow '{workflow_name}' not registered",
                error_kind="missing_workflow",
            )
            return

        # WS-2: виставляємо job_id у contextvar ДО запуску — це те, як
        # `Workflow.report_progress()` дізнається, що виконання відбувається
        # під async-job (і має право писати в WorkflowJob-рядок). Скидаємо у
        # finally незалежно від результату.
        token = current_job_id.set(job_id)

        # Monolith bugfix (WS-2): активуємо "рідний" сервіс цього workflow
        # (supergraph.service.monolith_import) ДО виклику `wf.run()` — інакше
        # лениві `from models.X import Y`/`from services.Y import Z` усередині
        # execute() резолвляться у порожній/чужий активний сервіс (раннер
        # виконується ПОЗА HTTP-запитом, де це нормально робить
        # `_ActivateServiceMiddleware`). No-op у distributed (немає
        # зареєстрованих `_SERVICE_DIRS`, activate() лише виставляє contextvar).
        svc_token = None
        svc_name = getattr(wf, "_service_name", None)
        if svc_name:
            from supergraph.service import monolith_import
            svc_token = monolith_import.activate(svc_name)

        try:
            # Запускаем workflow в свежей session — иначе будут гонки с runner's
            # claim session.
            wf_result = None
            async for session in self._get_session():
                try:
                    wf_result = await wf.run(input_payload, session)
                except Exception as e:
                    # Workflow.run() обычно сам всё ловит, но на всякий случай.
                    await session.rollback()
                    logger.exception(
                        f"AsyncWorkflowRunner: workflow '{workflow_name}' "
                        f"raised unexpected exception: {e}"
                    )
                    wf_result = None
                    err = str(e)
                    await self._mark_failed(job_id, error=err, error_kind="exception", wf=wf)
                    return
                break

            # Здесь wf_result — WorkflowResult.
            if wf_result is None:
                await self._mark_failed(
                    job_id,
                    error="Workflow returned no result",
                    error_kind="empty_result",
                    wf=wf,
                )
                return

            if wf_result.success:
                await self._mark_completed(job_id, result=wf_result.data, wf=wf)
            else:
                await self._mark_failed(
                    job_id,
                    error=wf_result.error or "Unknown error",
                    error_kind=wf_result.error_kind or "exception",
                    error_details=wf_result.error_details,
                    wf=wf,
                )

        except Exception as e:
            logger.exception(
                f"AsyncWorkflowRunner: error finalizing job {job_id}: {e}"
            )
            await self._mark_failed(job_id, error=str(e), error_kind="finalize_error", wf=wf)
        finally:
            current_job_id.reset(token)
            if svc_token is not None:
                from supergraph.service import monolith_import
                monolith_import.reset(svc_token)

    async def _mark_completed(self, job_id: int, result: Any, wf: Optional[Any] = None):
        row_snapshot = None
        async for session in self._get_session():
            try:
                stmt = select(self._job_model).where(self._job_model.id == job_id)
                row = (await session.execute(stmt)).scalar_one_or_none()
                if row is None:
                    return
                row.status = JOB_STATUS_COMPLETED
                row.result = _sanitize_for_json(result)
                row.completed_at = datetime.utcnow()
                row.updated_at = datetime.utcnow()
                await session.commit()
                row_snapshot = row
            except Exception as e:
                await session.rollback()
                logger.exception(
                    f"AsyncWorkflowRunner: mark_completed failed for {job_id}: {e}"
                )
            break
        await self._publish_terminal_frame(job_id, "completed", row_snapshot, wf)

    async def _mark_failed(
        self,
        job_id: int,
        error: str,
        error_kind: str,
        error_details: Any = None,
        wf: Optional[Any] = None,
    ):
        row_snapshot = None
        async for session in self._get_session():
            try:
                stmt = select(self._job_model).where(self._job_model.id == job_id)
                row = (await session.execute(stmt)).scalar_one_or_none()
                if row is None:
                    return
                row.status = JOB_STATUS_FAILED
                row.error = error
                row.error_kind = error_kind
                row.error_details = _sanitize_for_json(error_details) if error_details else None
                row.completed_at = datetime.utcnow()
                row.updated_at = datetime.utcnow()
                await session.commit()
                row_snapshot = row
            except Exception as e:
                await session.rollback()
                logger.exception(
                    f"AsyncWorkflowRunner: mark_failed failed for {job_id}: {e}"
                )
            break
        await self._publish_terminal_frame(job_id, "failed", row_snapshot, wf)

    async def _publish_terminal_frame(
        self,
        job_id: int,
        status: str,
        row: Optional[Any],
        wf: Optional[Any],
    ) -> None:
        """WS-2: publish the same `JobProgress` frame shape on COMPLETED/FAILED.

        `status` here is "completed"|"failed" (lowercase, matching the
        contract — distinct from the job row's own PENDING/RUNNING/COMPLETED/
        FAILED uppercase lifecycle constants). Carries the last known
        done/total/note off the row so a client that only ever listens for
        `JobProgress` (never polls `GET /workflows/jobs/{id}`) still gets a
        final done/total snapshot. Best-effort: redis is optional, and a
        publish failure must never surface as a job failure (the DB state
        is already authoritative and committed).
        """
        redis_url = getattr(wf, "_redis_url", None) if wf is not None else None
        if not redis_url:
            return
        try:
            import json
            import redis.asyncio as aioredis

            company_id = None
            done = total = note = None
            workflow_name = getattr(wf, "name", None)
            if row is not None:
                done = getattr(row, "progress_done", None)
                total = getattr(row, "progress_total", None)
                note = getattr(row, "progress_note", None)
                input_payload = getattr(row, "input_payload", None) or {}
                if isinstance(input_payload, dict):
                    company_id = input_payload.get("company_id")
                    if company_id is not None:
                        company_id = str(company_id)
                workflow_name = getattr(row, "workflow_name", workflow_name)

            frame = {
                "JobProgress": {
                    "job_id": job_id,
                    "service": getattr(wf, "_service_name", None) if wf is not None else None,
                    "workflow_name": workflow_name,
                    "company_id": company_id,
                    "status": status,
                    "done": done,
                    "total": total,
                    "note": note,
                }
            }
            channel = (
                f"job.progress.company:{company_id}" if company_id else "job.progress"
            )
            client = aioredis.from_url(redis_url, decode_responses=True)
            await client.publish(channel, json.dumps(frame, default=str, ensure_ascii=False))
            await client.aclose()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"AsyncWorkflowRunner: terminal JobProgress publish failed: {e}")

    async def _recover_orphaned_jobs(self):
        """RUNNING jobs которые stale (контейнер падал) → FAILED.

        Запускается ОДИН раз в start(). Не цикличный recovery — только startup-time.
        """
        cutoff = datetime.utcnow() - STALE_RUNNING_TIMEOUT
        async for session in self._get_session():
            try:
                stmt = select(self._job_model).where(
                    self._job_model.status == JOB_STATUS_RUNNING,
                    self._job_model.updated_at < cutoff,
                )
                rows = (await session.execute(stmt)).scalars().all()
                for row in rows:
                    row.status = JOB_STATUS_FAILED
                    row.error = "container_restart_recovery"
                    row.error_kind = "orphaned"
                    row.completed_at = datetime.utcnow()
                    row.updated_at = datetime.utcnow()
                if rows:
                    await session.commit()
                    logger.warning(
                        f"AsyncWorkflowRunner: marked {len(rows)} orphaned "
                        f"RUNNING jobs as FAILED on startup"
                    )
            except Exception as e:
                await session.rollback()
                logger.exception(
                    f"AsyncWorkflowRunner: orphan recovery error: {e}"
                )
            break


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sanitize_for_json(value: Any) -> Any:
    """Round-trip через JSON чтобы выкинуть не-сериализуемые типы (Decimal/date)."""
    if value is None:
        return None
    try:
        return json.loads(json.dumps(value, default=str, ensure_ascii=False))
    except Exception:
        return str(value)


__all__ = [
    "WorkflowJobMixin",
    "AsyncWorkflowRunner",
    "JOB_STATUS_PENDING",
    "JOB_STATUS_RUNNING",
    "JOB_STATUS_COMPLETED",
    "JOB_STATUS_FAILED",
    "current_job_id",
]

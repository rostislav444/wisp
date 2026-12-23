"""
Supergraph Workflows — service-local business logic execution.

Workflows run within a single DB transaction for atomicity.
Cross-service communication via Redis events.
"""

from .base import Workflow, WorkflowResult, WorkflowValidationError
from .router import create_workflow_router
from .discovery import discover_workflows
from .async_runner import (
    AsyncWorkflowRunner,
    WorkflowJobMixin,
    JOB_STATUS_PENDING,
    JOB_STATUS_RUNNING,
    JOB_STATUS_COMPLETED,
    JOB_STATUS_FAILED,
    current_job_id,
)

__all__ = [
    "Workflow",
    "WorkflowResult",
    "WorkflowValidationError",
    "create_workflow_router",
    "discover_workflows",
    "AsyncWorkflowRunner",
    "WorkflowJobMixin",
    "JOB_STATUS_PENDING",
    "JOB_STATUS_RUNNING",
    "JOB_STATUS_COMPLETED",
    "JOB_STATUS_FAILED",
    "current_job_id",
]

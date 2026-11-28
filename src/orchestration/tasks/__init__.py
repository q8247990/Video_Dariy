"""Application-layer use cases for asynchronous task lifecycle endpoints.

The endpoints under :mod:`src.api.v1.endpoints.tasks` previously reached
into Celery (``src.core.celery_app``) and the Celery-backed dispatcher
directly. This package wraps those flows behind use cases that depend
only on the composition-root :class:`~src.orchestration.bootstrap.Container`
and a caller-supplied SQLAlchemy ``Session`` — so the API layer is free
of infrastructure imports while the orchestration logic is reusable from
other entry points (CLI scripts, MCP tooling) in the future.

The use cases return plain dataclasses that the endpoint layer turns
into HTTP responses. Transaction ownership moved here with Wave 4: a use
case commits the caller-supplied ``Session`` exactly once, on success,
and trigger use cases additionally own the at-least-once broker delivery
ordering (stage the ``TaskDelivery`` intent with the business write,
commit, publish). Endpoints keep no ``db.commit()`` / ``db.query()``.
"""

from src.orchestration.tasks.use_case_analyze import trigger_analyze_use_case
from src.orchestration.tasks.use_case_build_full import trigger_full_build_use_case
from src.orchestration.tasks.use_case_delete_run import (
    DeleteTaskRunResult,
    delete_task_run_use_case,
)
from src.orchestration.tasks.use_case_dispatch import TaskDispatchResult
from src.orchestration.tasks.use_case_list_runs import list_task_runs
from src.orchestration.tasks.use_case_retry import RetryResult, retry_task
from src.orchestration.tasks.use_case_stop_retry import (
    RetryTaskRunResult,
    StopTaskRunResult,
    retry_task_run_use_case,
    stop_task_run_use_case,
)
from src.orchestration.tasks.use_case_summarize import trigger_summarize_use_case

__all__ = [
    "DeleteTaskRunResult",
    "RetryResult",
    "RetryTaskRunResult",
    "StopTaskRunResult",
    "TaskDispatchResult",
    "delete_task_run_use_case",
    "list_task_runs",
    "retry_task",
    "retry_task_run_use_case",
    "stop_task_run_use_case",
    "trigger_analyze_use_case",
    "trigger_full_build_use_case",
    "trigger_summarize_use_case",
]

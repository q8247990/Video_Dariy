"""Stop / retry use cases for asynchronous task lifecycle endpoints.

These functions encapsulate the orchestration that used to live directly
in :mod:`src.api.v1.endpoints.tasks`:

* ``stop_task_run_use_case`` looks up the ``TaskRun`` row, asks the
  composition-root :class:`~src.ports.task_control.TaskControlPort`
  to revoke the Celery ``task_id`` (``terminate=True``), and updates the
  row's status / cancellation flag in the caller-supplied ``Session``.
  Revoke errors are caught and surfaced as a ``5001`` business error so
  the HTTP layer maps them to ``502`` without leaking infrastructure
  details.

* ``retry_task_run_use_case`` delegates to
  :func:`src.orchestration.tasks.use_case_retry.retry_task`, handing it the
  ``TaskDispatcherPort`` from the composition root — so neither the
  endpoint nor the retry orchestration needs to import
  :mod:`src.infrastructure.tasks.celery_dispatcher` directly.

The use cases own **no** SQLAlchemy session instance — the caller passes the
request-scoped ``Session`` — but they do own the transaction boundary: each
one commits on success only, and never commits a rejected mutation. Retry
additionally wraps the orchestration in :func:`pending_deliveries` and flushes
the staged broker intents after the commit, i.e. it owns the at-least-once
delivery ordering the endpoints used to hand-roll.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from src.core.i18n import t
from src.domain.enums import TaskStatus
from src.models.task_run import TaskRun
from src.orchestration.bootstrap import Container
from src.orchestration.tasks.use_case_retry import retry_task
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries
from src.services.pipeline_state import apply_task_status

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StopTaskRunResult:
    """Result of :func:`stop_task_run_use_case`.

    ``error_code`` follows the project's business error convention
    (``0`` on success; ``4002`` / ``4004`` / ``5001`` on failure). The
    ``payload`` field carries the ``task_run_id`` / ``status`` /
    ``cancel_requested`` triple that the legacy endpoint returned, so
    callers can construct identical HTTP response bodies.
    """

    error_code: int
    error_message: str
    payload: dict[str, object] | None = None


@dataclass(frozen=True)
class RetryTaskRunResult:
    """Result of :func:`retry_task_run_use_case`.

    On success ``task_id`` carries the Celery task identifier and
    ``error_code`` is ``0``. On failure ``error_code`` is the business
    code returned by :func:`src.orchestration.tasks.use_case_retry.retry_task` and
    ``task_id`` (when set) is the duplicate task's identifier, matching
    the legacy endpoint response.
    """

    error_code: int
    error_message: str
    task_id: str | None = None


def stop_task_run_use_case(
    *,
    db: Session,
    task_run_id: int,
    locale: str,
    container: Container,
) -> StopTaskRunResult:
    """Revoke a queued / running task and update its ``TaskRun``.

    Behaviour matches the legacy :func:`src.api.v1.endpoints.tasks.stop_task_run`
    endpoint exactly:

    * ``404`` → business code ``4002`` (``task.run_not_found``)
    * Row not in ``{PENDING, RUNNING}`` → ``4004`` (``task.only_active_can_stop``)
    * Revoke failure → ``5001`` (``task.stop_failed``) and no status mutation
    * Otherwise: ``cancel_requested = True``; ``PENDING`` rows flip to
      ``CANCELLED`` with a finished_at timestamp; ``RUNNING`` rows keep
      their status and receive the ``task.cancel_requested`` message. The
      caller session is committed once (and only once) the mutation is
      recorded.
    """

    row = db.query(TaskRun).filter(TaskRun.id == task_run_id).first()
    if row is None:
        return StopTaskRunResult(error_code=4002, error_message=t("task.run_not_found", locale))

    if row.status not in {TaskStatus.PENDING, TaskStatus.RUNNING}:
        return StopTaskRunResult(
            error_code=4004,
            error_message=t("task.only_active_can_stop", locale),
        )

    if row.queue_task_id:
        try:
            container.task_control.revoke(row.queue_task_id, terminate=True)
        except Exception as exc:
            logger.exception("Failed to revoke task_id=%s", row.queue_task_id)
            return StopTaskRunResult(
                error_code=5001,
                error_message=t("task.stop_failed", locale, error=exc),
            )

    row.cancel_requested = True
    if row.status == TaskStatus.PENDING:
        apply_task_status(
            db,
            row,
            TaskStatus.CANCELLED,
            reason="cancelled_before_exec",
            source="stop_task_run_use_case",
        )
        row.message = t("task.cancelled_before_exec", locale)
        row.finished_at = datetime.now(timezone.utc)
    else:
        row.message = t("task.cancel_requested", locale)

    payload = {
        "task_run_id": row.id,
        "status": row.status,
        "cancel_requested": row.cancel_requested,
    }
    db.commit()
    return StopTaskRunResult(error_code=0, error_message="", payload=payload)


def retry_task_run_use_case(
    *,
    db: Session,
    task_run_id: int,
    locale: str,
    container: Container,
) -> RetryTaskRunResult:
    """Retry a failed/timeout/cancelled task via the dispatcher port.

    OperationalError raised by the underlying broker is converted into
    the existing ``5001`` business code (``task.queue_unavailable``) to
    preserve the legacy HTTP status mapping (``502``). All other
    validation outcomes are produced by
    :func:`src.orchestration.tasks.use_case_retry.retry_task` and returned verbatim.

    The dispatch intent is staged inside :func:`pending_deliveries`; on
    success the session is committed and the staged intents flushed to the
    broker (at-least-once, published only after the commit). Failure paths
    commit nothing.
    """

    from kombu.exceptions import OperationalError  # local import — keeps use case hermetic in tests

    with pending_deliveries() as deliveries:
        row = db.query(TaskRun).filter(TaskRun.id == task_run_id).first()
        if row is None:
            return RetryTaskRunResult(
                error_code=4002, error_message=t("task.run_not_found", locale)
            )

        try:
            result = retry_task(db, row, container.dispatcher)
        except OperationalError as exc:
            logger.exception("Failed to retry task run id=%s", task_run_id)
            return RetryTaskRunResult(
                error_code=5001,
                error_message=t("task.queue_unavailable", locale, error=exc),
            )

        if not result.success:
            return RetryTaskRunResult(
                error_code=result.error_code,
                error_message=result.error_message,
                task_id=result.task_id,
            )

        db.commit()
        flush_task_deliveries(db, deliveries)

    return RetryTaskRunResult(
        error_code=0,
        error_message="",
        task_id=result.task_id,
    )


__all__ = [
    "RetryTaskRunResult",
    "StopTaskRunResult",
    "retry_task_run_use_case",
    "stop_task_run_use_case",
]

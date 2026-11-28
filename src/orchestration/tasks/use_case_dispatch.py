"""Shared commit-then-publish delivery flow for task-trigger use cases.

Every entry point that enqueues a Celery task has to keep the delivery
contract described in ADR 0013:

* the dispatcher stages one ``TaskDelivery`` intent row in the **same**
  transaction as the business write (:func:`src.services.dispatch.outbox.record_delivery`);
* the transaction is committed;
* only after the commit are the staged intents pushed to the broker
  (:func:`src.services.dispatch.outbox.flush_task_deliveries`).

A broker outage (``kombu.exceptions.OperationalError``) therefore rolls the
business write back and surfaces as business code ``5001`` (mapped to HTTP
502), never a half-committed task with no delivery intent.

This helper owns that ordering so trigger use cases only build their
command and the transport layer stays free of delivery plumbing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from src.core.i18n import t
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskDispatchResult:
    """Outcome of a trigger use case.

    ``error_code`` follows the project's business code convention (``0`` on
    success, ``4002`` / ``4004`` / ``5001`` on failure); ``task_id`` carries
    the broker task identifier the dispatcher returned.
    """

    error_code: int
    error_message: str = ""
    task_id: str | None = None


def run_dispatch_with_delivery(
    db: Session,
    *,
    locale: str,
    task_type: str,
    target: object,
    dispatch: Callable[[], str | None],
) -> TaskDispatchResult:
    """Run ``dispatch`` inside the commit-then-publish delivery flow.

    Args:
        db: Caller-owned (request scoped) SQLAlchemy session; this helper
            commits it on success and rolls it back on a broker failure.
        locale: Locale used for the ``task.queue_unavailable`` message.
        task_type / target: Observability context written to the dispatch
            log lines (object ids only, never payloads).
        dispatch: Callable staging the ``TaskRun`` + delivery intent and
            returning the broker ``task_id``.

    Returns:
        :class:`TaskDispatchResult` — ``0`` with the ``task_id`` on success,
        or ``5001`` when the broker refused the enqueue (already rolled back).
    """

    # Local import keeps this module importable without pulling Celery into
    # entry points that never dispatch (mirrors ``use_case_stop_retry``).
    from kombu.exceptions import OperationalError

    with pending_deliveries() as deliveries:
        try:
            task_id = dispatch()
            db.commit()
            flush_task_deliveries(db, deliveries)
        except OperationalError as exc:
            db.rollback()
            logger.exception("Failed to enqueue %s task for target=%s", task_type, target)
            return TaskDispatchResult(
                error_code=5001,
                error_message=t("task.queue_unavailable", locale, error=exc),
            )

    logger.info(
        "dispatched task task_type=%s target=%s task_id=%s",
        task_type,
        target,
        task_id,
    )
    return TaskDispatchResult(error_code=0, task_id=task_id)


__all__ = ["TaskDispatchResult", "run_dispatch_with_delivery"]

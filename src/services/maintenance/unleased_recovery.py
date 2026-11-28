"""Unleased-pending recovery — time out PENDING tasks never picked up.

The :mod:`.unleased_recovery` policy handles the "broker message was
lost / worker never picked up the task" case. It is a self-contained
policy module so the heartbeat aggregator can call it independently
and the unit tests can pin its behaviour against a minimal TaskRun
table.

The two policies:

* :func:`recover_unleased_pending_tasks` — sweep PENDING rows whose
  ``lease_expires_at IS NULL`` (no worker ever leased them) and whose
  ``created_at`` is older than
  ``PENDING_UNLEASED_TIMEOUT_SECONDS``; **analyzer rows are never
  touched here**. A pending analyzer row is indistinguishable from a
  broker message still sitting in the single-concurrency vision queue,
  so wall-clock age is not evidence of message loss. Age alone never
  re-dispatches analysis work; stale rows are surfaced by
  :func:`src.services.observability.metrics.pending_backlog_metrics`
  for operator action
  (manual ``POST /api/v1/tasks/analyze/{session_id}``).
* :func:`recover_orphan_pending_tasks` — sweep PENDING rows whose
  lease *did* expire (the worker held a lease, then crashed); the
  analyzer lease-expiry path delegates to
  :func:`~src.services.maintenance.analysis_recovery.resume_lost_analysis`.

Each helper returns the deterministic ``int`` counter the heartbeat
aggregator reports as ``pending_recovered``.

Daily-summary attempts are **not** terminalized here by design: a
PENDING ``TaskRun`` never has a correlated
``DailySummaryGenerationAttempt`` — the worker claims the attempt only
after binding the row to RUNNING — so the attempt watchdog lives
exclusively in :mod:`.running_lease_recovery` (its
``on_daily_summary_terminal`` callback).

Concurrency safety
==================

Both sweeps issue the PENDING-row SELECT with ``with_for_update()``
(``SELECT ... FOR UPDATE``) so concurrent heartbeat/worker recoveries
claim each row exclusively. Without the lock, two sweeps can read the same PENDING
rows, each flip them to TIMEOUT, and both inflate their
``pending_recovered`` counter — the double-claim that
``tests/integration/test_dispatch_maintenance_postgres.py::test_concurrent_orphan_recovery_creates_one_recovery``
spec pins down.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from src.core.celery_app import celery_app
from src.core.config import settings
from src.core.time_utils import as_utc
from src.domain.enums import TaskStatus, TaskType
from src.models.task_run import TaskRun
from src.ports.task_dispatcher import TaskDispatcherPort
from src.services.maintenance.analysis_recovery import resume_lost_analysis
from src.services.pipeline_state import apply_task_status

logger = logging.getLogger(__name__)


def recover_unleased_pending_tasks(
    db: Session,
    now: datetime,
) -> int:
    """Time out non-analysis PENDING tasks that were never leased by a worker.

    Covers broker message loss / worker outage for the low-latency
    queues. Without this, such a task stays pending forever and, for
    session builds, keeps deferring hot scans.

    **Analysis rows are deliberately excluded** (C-plan decision): a
    pending analyzer row with ``lease_expires_at IS NULL`` may simply
    be a broker message still waiting behind a long backlog on the
    single-concurrency vision worker. Age is not proof that the
    message was lost, so re-dispatching on age would duplicate the
    still-queued work. Published-but-lost messages are accepted as an
    outage case (Redis is AOF-backed); stale pending rows are exposed
    via :func:`src.services.observability.metrics.pending_backlog_metrics`
    and recovered
    by an operator, or by the lease-based policies once a worker has
    actually taken the task.

    For the remaining task types the broker-side revoke
    (``celery_app.control.revoke``) is issued when ``queue_task_id``
    is set so a late broker delivery cannot re-bind and resurrect the
    timed-out row via
    :func:`src.services.dispatch.worker_bind.bind_or_create_running_task_run`'s
    queue_task_id path.

    Returns the deterministic count of rows this call recovered.
    """
    unleased_before = now - timedelta(seconds=settings.PENDING_UNLEASED_TIMEOUT_SECONDS)
    pending_tasks = (
        db.query(TaskRun)
        .filter(
            TaskRun.status == TaskStatus.PENDING,
            TaskRun.lease_expires_at.is_(None),
            TaskRun.created_at <= unleased_before,
        )
        .order_by(TaskRun.created_at.asc())
        .with_for_update()
        .all()
    )

    recovered = 0
    for item in pending_tasks:
        if item.cancel_requested:
            continue
        if item.task_type == TaskType.SESSION_ANALYSIS:
            # Never age-recover a queued analyzer: the message may still
            # be in the broker. Surface it via /metrics instead.
            continue
        if item.queue_task_id:
            try:
                celery_app.control.revoke(item.queue_task_id, terminate=True)
            except Exception:
                logger.exception("Failed to revoke unleased task_id=%s", item.queue_task_id)
        apply_task_status(
            db,
            item,
            TaskStatus.TIMEOUT,
            reason="pending_task_never_leased",
            source="recover_unleased_pending_tasks",
        )
        item.finished_at = now
        item.message = "Pending task was never picked up by a worker; timed out"
        recovered += 1

    return recovered


def recover_orphan_pending_tasks(
    db: Session,
    now: datetime,
    *,
    dispatcher: TaskDispatcherPort,
) -> int:
    """Time out PENDING tasks whose worker lease expired.

    Sweeps the two disjoint PENDING populations:

    * never-leased (``lease_expires_at IS NULL``) — delegates to
      :func:`recover_unleased_pending_tasks` (which skips analyzer
      rows: they may still be queued).
    * lease-expired (``lease_expires_at <= now``) — the analyzer
      branch delegates to
      :func:`~src.services.maintenance.analysis_recovery.resume_lost_analysis`,
      every other task type is finalised as ``TIMEOUT``.

    Returns the deterministic count of rows that flipped to a
    terminal status in this call (the heartbeat aggregator reports
    it as ``pending_recovered``). Each lease-expired row is recovered
    inside its own ``db.begin_nested()`` SAVEPOINT — the heartbeat
    owns the single sweep-wide commit, so a lost CAS or a dispatcher
    error on one row rolls back only that row and the counter reflects
    rows that actually applied.
    """
    recovered = recover_unleased_pending_tasks(db, now)
    stale_before = now - timedelta(seconds=settings.ANALYSIS_PENDING_GRACE_SECONDS)
    pending_tasks = (
        db.query(TaskRun)
        .filter(TaskRun.status == TaskStatus.PENDING, TaskRun.created_at <= stale_before)
        .order_by(TaskRun.created_at.asc())
        .with_for_update()
        .all()
    )

    for item in pending_tasks:
        if (
            item.cancel_requested
            or item.lease_expires_at is None
            or as_utc(item.lease_expires_at) > now
        ):
            continue
        try:
            with db.begin_nested():
                if item.task_type == TaskType.SESSION_ANALYSIS:
                    applied = resume_lost_analysis(db, item, now, dispatcher=dispatcher)
                else:
                    apply_task_status(
                        db,
                        item,
                        TaskStatus.TIMEOUT,
                        reason="pending_task_lease_expired",
                        source="recover_orphan_pending_tasks",
                    )
                    item.finished_at = now
                    item.message = "Pending task orphaned after expired worker lease"
                    applied = True
        except Exception:
            logger.exception(
                "Orphan-pending recovery failed for task_run_id=%s task_type=%s; sweep continues",
                item.id,
                item.task_type,
            )
            applied = False

        if applied:
            recovered += 1

    return recovered


__all__ = [
    "recover_orphan_pending_tasks",
    "recover_unleased_pending_tasks",
]

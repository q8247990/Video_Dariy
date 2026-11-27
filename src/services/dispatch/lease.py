"""Lease policy — take, renew and verify worker leases on a TaskRun row.

The lease is the heart-beat the maintenance recovery policy uses to
distinguish a live worker from a crashed one:

* Each :func:`src.services.dispatch.worker_bind.bind_or_create_running_task_run`
  call stamps ``lease_expires_at = now + ANALYSIS_LEASE_SECONDS``.
* Every durable worker write (checkpoint gate / finalize fence in
  :mod:`src.services.analysis`) calls :func:`renew_task_lease` as its
  ownership gate: a conditional UPDATE against the worker's OWN
  TaskRun row that doubles as the lease push-forward.
* The maintenance heartbeat (``recover_timed_out_tasks``) treats a
  TaskRun whose ``lease_expires_at`` has passed as crashed,
  terminalizes the row (TIMEOUT) and re-dispatches a fresh TaskRun, so
  the zombie's gate predicate can never match again.

The renewal is a **single compare-and-set UPDATE** —
``id = task_run_id AND status = 'running' AND lease_owner = lease_owner``
— and returns whether it applied. ``applied=False`` means the row is
missing, no longer RUNNING (recovery terminalized it), or owned by a
different worker (take-over); callers performing worker writes must
treat that as fencing loss and abandon (raise
:class:`src.services.analysis.contracts.LateWorkerFencingError`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.pipeline_constants import TaskStatus
from src.models.task_run import TaskRun


def renew_task_lease(db: Session, task_run_id: int, lease_owner: str | None) -> bool:
    """Push ``lease_expires_at`` forward by ``ANALYSIS_LEASE_SECONDS``.

    The UPDATE only matches while the worker still owns the row
    (``status = RUNNING`` and ``lease_owner`` equal to the value the
    claim captured, ``NULL`` included). It never mutates
    ``lease_owner`` / ``status`` — ownership changes belong to the bind
    and recovery paths, not to the lease heart-beat.

    Returns ``True`` when the row was renewed, ``False`` when the gate
    matched zero rows:

    * the row is missing (recovery already finalized it),
    * the row is no longer RUNNING (a concurrent recovery beat us to
      it and flipped it to TIMEOUT), or
    * ``lease_owner`` no longer matches (a take-over claimed it).
    """
    now = datetime.now(timezone.utc)
    updated = (
        db.query(TaskRun)
        .filter(
            TaskRun.id == task_run_id,
            TaskRun.status == TaskStatus.RUNNING,
            TaskRun.lease_owner == lease_owner,
        )
        .update(
            {
                TaskRun.last_heartbeat_at: now,
                TaskRun.lease_expires_at: now + timedelta(seconds=settings.ANALYSIS_LEASE_SECONDS),
            },
            synchronize_session=False,
        )
    )
    return bool(updated)


__all__ = ["renew_task_lease"]

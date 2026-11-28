"""Retention cleanup — delete terminal TaskRun rows older than the threshold.

The :func:`cleanup_old_task_runs` policy runs **once per hour** from
the heartbeat aggregator (when ``now.minute == 0``). It is the **only**
row-pruning policy in the maintenance package, and it prunes exactly
two operational-history tables:

* ``task_run`` rows whose ``created_at`` predates the window **and**
  whose status is terminal (
  :data:`src.services.dispatch.constants.TERMINAL_TASK_STATUSES`).
  Non-terminal (``pending`` / ``running``) rows are **never** deleted
  regardless of age — lease / recovery policies own their lifecycle,
  not retention.
* terminal (``published`` / ``failed``) ``outbox_event`` rows past the
  same threshold. ``outbox_event`` carries a ``task_run_id`` FK with
  ``ON DELETE SET NULL`` (it used to be ``RESTRICT``, which made every
  hourly heartbeat raise ``ForeignKeyViolation`` and permanently kill
  both the retention and the missing-file sweep), so those rows are
  pruned **before** the TaskRun sweep and the retired delivery ledger
  cannot grow forever. ``daily_summary_attempt`` rows also carry a
  SET NULL FK and outlive the window on purpose (append-only audit).

**Business facts are not logs and are never cleaned here.** The
historical "delete old log rows" behaviour is retired together with
the dropped log tables; nothing may re-add it for the surviving
business-fact tables:

* :class:`src.models.chat_query.ChatQuery` is the family Q&A history
  surfaced by the chat history page — a business record, not a log.
* :class:`src.models.llm_usage.LLMUsage` is the accounting source for
  per-provider daily token quotas
  (:func:`src.services.llm_qos.enforce_token_quota` sums these rows)
  and the usage dashboards — a business record, not a log.

The threshold is :data:`src.services.maintenance.constants.CLEANUP_DAYS`
(``7``); ``cleanup_old_task_runs`` accepts ``now`` as an explicit
parameter so tests can pin the deletion window deterministically.

The bulk ``DELETE`` uses ``synchronize_session=False`` so SQLAlchemy
does not try to fetch every matched row into the session's identity
map.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from src.models.outbox import OutboxEvent
from src.models.task_run import TaskRun
from src.services.dispatch.constants import TERMINAL_TASK_STATUSES
from src.services.maintenance.constants import cleanup_threshold

logger = logging.getLogger(__name__)

#: Outbox lifecycle states that never change again and may be pruned.
TERMINAL_OUTBOX_STATUSES: tuple[str, ...] = ("published", "failed")


def cleanup_old_task_runs(db: Session, now: datetime) -> int:
    """Delete terminal TaskRun rows whose ``created_at`` is older than 7 days.

    Prunes terminal ``outbox_event`` rows past the same threshold first
    so the TaskRun bulk DELETE cannot be blocked by a RESTRICT-style
    reference, then deletes the TaskRun rows. Only the terminal status
    set is eligible; ``pending`` / ``running`` rows survive any age.
    Business facts (``ChatQuery`` / ``LLMUsage``) are deliberately
    outside this sweep — see the module docstring. Returns the
    deterministic count of deleted ``task_run`` rows (the heartbeat
    aggregator reports it as ``logs_deleted``).
    """
    threshold = cleanup_threshold(now)
    outbox_deleted = (
        db.query(OutboxEvent)
        .filter(
            OutboxEvent.created_at < threshold,
            OutboxEvent.status.in_(TERMINAL_OUTBOX_STATUSES),
        )
        .delete(synchronize_session=False)
    )
    outbox_deleted = int(outbox_deleted or 0)
    if outbox_deleted:
        logger.info(
            "Retention deleted %s terminal outbox_event rows older than %s",
            outbox_deleted,
            threshold,
        )
    # Terminal-only: the status filter is the load-bearing guard that
    # keeps live (pending/running) runs out of the sweep. ChatQuery and
    # LLMUsage are business facts (chat history / token-quota
    # accounting), not logs — they are intentionally absent here.
    deleted = (
        db.query(TaskRun)
        .filter(
            TaskRun.created_at < threshold,
            TaskRun.status.in_(TERMINAL_TASK_STATUSES),
        )
        .delete(synchronize_session=False)
    )
    return int(deleted or 0)


__all__ = ["TERMINAL_OUTBOX_STATUSES", "cleanup_old_task_runs"]

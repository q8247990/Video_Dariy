"""Running-lease recovery — recover RUNNING tasks whose lease expired.

The :func:`recover_timed_out_tasks` policy is the "crashed worker"
detector. It scans the ``task_log`` table for RUNNING rows whose
``lease_expires_at`` has passed and whose per-task-type timeout
window has elapsed, then either:

* re-queues the analyzer lease-expiry case via the analysis
  recovery helper (:mod:`.analysis_recovery`), or
* marks the row TIMEOUT with an operator-facing message, or
* finalizes a ``cancel_requested`` row whose lease expired as
  CANCELLED (the zombie case: a worker killed out-of-band never
  observes the flag).

Whenever a ``DAILY_SUMMARY_GENERATION`` row reaches TIMEOUT or
CANCELLED here, the injected ``on_daily_summary_terminal`` callback
terminalizes the correlated ``DailySummaryGenerationAttempt`` — the
attempt repository lives in the application layer, which this service
must not import (architecture boundary).

This loop issued a per-row SELECT for the
``SessionAnalysisCheckpoint`` count and the
``SessionAnalysisCheckpoint.attempt_count`` max — the classic N+1.
This module replaces those with **two batched aggregate queries**
before the loop so the loop body only mutates rows. The C901 budget
is honoured by splitting the per-task-type timeout computation into
:func:`_task_timeout_seconds_for` (pure data, no DB) plus a single
helper that loads the analysis checkpoint aggregates in one go.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func
from sqlalchemy.orm import Session

from src.core.celery_app import celery_app
from src.core.config import settings
from src.core.pipeline_constants import SessionAnalysisStatus, TaskStatus, TaskType
from src.core.time_utils import _as_utc
from src.models.session_analysis_checkpoint import SessionAnalysisCheckpoint
from src.models.task_log import TaskLog
from src.orchestration.ports.task_dispatcher import TaskDispatcherPort
from src.services.maintenance.analysis_recovery import resume_lost_analysis
from src.services.maintenance.constants import (
    ANALYSIS_BASE_TIMEOUT_SECONDS,
    ANALYSIS_RETRY_GRACE_SECONDS,
    DAILY_SUMMARY_TIMEOUT_SECONDS,
    FULL_BUILD_TIMEOUT_SECONDS,
    HOT_BUILD_TIMEOUT_SECONDS,
)
from src.services.pipeline_state import apply_task_status, transition_session

logger = logging.getLogger(__name__)

#: Outcome vocabulary handed to :data:`DailySummaryTerminalCallback` when
#: this sweep terminalizes a ``DAILY_SUMMARY_GENERATION`` row.
DailySummaryTerminalOutcome = Literal["timed_out", "cancelled"]

#: Terminalization hook for daily-summary attempts. The sweep flips the
#: ``TaskLog`` row; the correlated ``DailySummaryGenerationAttempt``
#: lives behind the application-layer repository, which
#: ``src/services/**`` must not import (architecture boundary). The
#: heartbeat orchestrator (tasks layer) injects a callable that
#: resolves ``task_log_id`` to the active attempt and drives it to
#: ``timed_out`` / ``cancelled``. Called inside the row's SAVEPOINT:
#: a callback failure rolls back that row's terminalization and the
#: sweep continues, retrying the whole row on the next heartbeat.
DailySummaryTerminalCallback = Callable[[int, DailySummaryTerminalOutcome], None]


def _load_analysis_aggregates(db: Session, session_ids: set[int]) -> dict[int, dict[str, int]]:
    """Return ``{session_id: {checkpoint_count, retry_count}}`` in two batched queries.

    Replaces the per-row ``SELECT count(*)`` / ``SELECT max(attempt_count)``
    pair the monolith issued inside its loop. Each
    :class:`TaskLog` whose ``task_type == SESSION_ANALYSIS`` now
    does an O(1) dict lookup against this snapshot.
    """
    if not session_ids:
        return {}
    checkpoint_count_by_session: dict[int, int] = {
        row[0]: row[1]
        for row in db.query(
            SessionAnalysisCheckpoint.session_id, func.count(SessionAnalysisCheckpoint.id)
        )
        .filter(
            SessionAnalysisCheckpoint.session_id.in_(session_ids),
            SessionAnalysisCheckpoint.state == "success",
        )
        .group_by(SessionAnalysisCheckpoint.session_id)
        .all()
    }
    retry_count_by_session: dict[int, int] = {
        row[0]: row[1]
        for row in db.query(
            SessionAnalysisCheckpoint.session_id,
            func.max(SessionAnalysisCheckpoint.attempt_count),
        )
        .filter(SessionAnalysisCheckpoint.session_id.in_(session_ids))
        .group_by(SessionAnalysisCheckpoint.session_id)
        .all()
    }
    aggregates: dict[int, dict[str, int]] = {}
    for session_id in session_ids:
        aggregates[session_id] = {
            "checkpoint_count": checkpoint_count_by_session.get(session_id, 0),
            "retry_count": retry_count_by_session.get(session_id, 0),
        }
    return aggregates


def _load_last_progress(db: Session) -> dict[int, datetime]:
    """Return ``{session_id: most_recent_success_completed_at}`` (single batched query)."""
    rows = (
        db.query(
            SessionAnalysisCheckpoint.session_id,
            func.max(SessionAnalysisCheckpoint.completed_at),
        )
        .filter(
            SessionAnalysisCheckpoint.state == "success",
            SessionAnalysisCheckpoint.completed_at.is_not(None),
        )
        .group_by(SessionAnalysisCheckpoint.session_id)
        .all()
    )
    return {row[0]: row[1] for row in rows if row[1] is not None}


def _task_timeout_seconds_for(
    task_log: TaskLog,
    *,
    analysis_aggregates: dict[int, dict[str, int]],
) -> int:
    """Pick the per-task-type timeout window. Pure data, no DB.

    ``ANALYSIS_*`` rows look up ``analysis_aggregates`` (the batched
    dict loaded by :func:`_load_analysis_aggregates`) so the loop
    stays free of per-row SELECTs.
    """
    if task_log.task_type == TaskType.SESSION_BUILD:
        detail = task_log.detail_json if isinstance(task_log.detail_json, dict) else {}
        if detail.get("scan_mode") == "full":
            return FULL_BUILD_TIMEOUT_SECONDS
        return HOT_BUILD_TIMEOUT_SECONDS

    if task_log.task_type == TaskType.SESSION_ANALYSIS:
        if task_log.task_target_id is None:
            return settings.ANALYSIS_PROGRESS_GRACE_SECONDS
        aggregate = analysis_aggregates.get(task_log.task_target_id, {})
        retry_count = int(aggregate.get("retry_count") or 0)
        checkpoint_count = int(aggregate.get("checkpoint_count") or 0)
        retry_grace = retry_count * ANALYSIS_RETRY_GRACE_SECONDS
        progress_grace = settings.ANALYSIS_PROGRESS_GRACE_SECONDS + retry_grace
        if checkpoint_count:
            return max(settings.ANALYSIS_PROGRESS_GRACE_SECONDS, progress_grace)
        return max(ANALYSIS_BASE_TIMEOUT_SECONDS, progress_grace)

    if task_log.task_type == TaskType.DAILY_SUMMARY_GENERATION:
        return DAILY_SUMMARY_TIMEOUT_SECONDS

    return ANALYSIS_BASE_TIMEOUT_SECONDS


def _is_lease_expired(item: TaskLog, now: datetime) -> bool:
    return item.lease_expires_at is not None and _as_utc(item.lease_expires_at) <= now


def _finalize_cancelled_lease(
    db: Session,
    item: TaskLog,
    *,
    now: datetime,
    on_daily_summary_terminal: DailySummaryTerminalCallback | None = None,
) -> bool:
    """Finalize a lease-expired, cancel-requested RUNNING row as CANCELLED.

    A worker killed out-of-band (``docker compose down``) leaves a
    RUNNING row that requested cancellation but never observed the flag
    before dying. Once the lease is expired no live worker owns the row,
    so the recovery loop finalizes it instead of re-dispatching: the
    analyzer is **never** resumed for a cancelled run. For
    ``SESSION_ANALYSIS`` the owning :class:`VideoSession` rolls back
    ``ANALYZING -> SEALED`` (mirroring
    :func:`src.services.analysis.finalize.cancel_session`) so the
    session is not stranded in ``analyzing``. For
    ``DAILY_SUMMARY_GENERATION`` the injected
    ``on_daily_summary_terminal`` callback terminalizes the correlated
    attempt (``cancelled``) inside this row's SAVEPOINT.

    Returns ``True`` so the caller counts the row as recovered.
    """
    if item.queue_task_id:
        try:
            celery_app.control.revoke(item.queue_task_id, terminate=True)
        except Exception:
            logger.exception("Failed to revoke cancelled task_id=%s", item.queue_task_id)

    if item.task_type == TaskType.SESSION_ANALYSIS and item.task_target_id is not None:
        transition_session(
            db,
            item.task_target_id,
            SessionAnalysisStatus.ANALYZING,
            SessionAnalysisStatus.SEALED,
            reason="recover_cancelled_lease",
            source="recover_timed_out_tasks",
            task_log=item,
            force=True,
        )

    apply_task_status(
        db,
        item,
        TaskStatus.CANCELLED,
        reason="recover_cancelled_lease",
        source="recover_timed_out_tasks",
    )
    item.finished_at = now
    item.message = "Task cancelled after lease expiry (worker lost)"
    if item.task_type == TaskType.DAILY_SUMMARY_GENERATION and on_daily_summary_terminal:
        on_daily_summary_terminal(int(item.id), "cancelled")
    return True


def _handle_running_item(
    db: Session,
    item: TaskLog,
    *,
    now: datetime,
    analysis_aggregates: dict[int, dict[str, int]],
    last_progress_by_session: dict[int, datetime],
    dispatcher: TaskDispatcherPort,
    on_daily_summary_terminal: DailySummaryTerminalCallback | None = None,
) -> bool:
    """One iteration of the lease-expiry loop; ``True`` only when the row's CAS applied."""
    lease_expired = _is_lease_expired(item, now)
    if item.cancel_requested:
        # The worker still owns a fresh lease: let it observe the flag
        # and finalize itself. Once the lease expires the worker is gone
        # and the recovery loop finalizes the zombie row as CANCELLED.
        if not lease_expired:
            return False
        return _finalize_cancelled_lease(
            db,
            item,
            now=now,
            on_daily_summary_terminal=on_daily_summary_terminal,
        )

    started_at = _as_utc(item.started_at or item.created_at)
    timeout_seconds = _task_timeout_seconds_for(item, analysis_aggregates=analysis_aggregates)
    last_progress: datetime | None = None
    if item.task_type == TaskType.SESSION_ANALYSIS and item.task_target_id is not None:
        last_progress = last_progress_by_session.get(item.task_target_id)
        if last_progress is not None:
            last_progress = _as_utc(last_progress)
    timeout_anchor = _as_utc(last_progress or item.last_heartbeat_at or started_at)
    if timeout_anchor + timedelta(seconds=timeout_seconds) > now or not lease_expired:
        return False

    if item.queue_task_id:
        try:
            celery_app.control.revoke(item.queue_task_id, terminate=True)
        except Exception:
            logger.exception("Failed to revoke timed-out task_id=%s", item.queue_task_id)

    if item.task_type == TaskType.SESSION_ANALYSIS:
        # ``resume_lost_analysis`` reports whether its CAS applied; a lost
        # race must not inflate the sweep's counter.
        return resume_lost_analysis(db, item, now, dispatcher=dispatcher)

    apply_task_status(
        db,
        item,
        TaskStatus.TIMEOUT,
        reason="lease_timeout",
        source="recover_timed_out_tasks",
    )
    item.message = f"Task timed out after {timeout_seconds} seconds"
    item.finished_at = now
    if item.task_type == TaskType.DAILY_SUMMARY_GENERATION and on_daily_summary_terminal:
        on_daily_summary_terminal(int(item.id), "timed_out")
    return True


def recover_timed_out_tasks(
    db: Session,
    now: datetime,
    *,
    dispatcher: TaskDispatcherPort,
    on_daily_summary_terminal: DailySummaryTerminalCallback | None = None,
) -> int:
    """Recover RUNNING tasks whose lease expired.

    Single batched pass: one SELECT for the RUNNING rows, two
    batched aggregate queries for the analysis checkpoint counts,
    one batched SELECT for the latest progress timestamp. The loop
    body only mutates rows.

    ``on_daily_summary_terminal`` (optional) terminalizes the
    correlated daily-summary attempt whenever this sweep flips a
    ``DAILY_SUMMARY_GENERATION`` row to TIMEOUT or CANCELLED; the
    heartbeat orchestrator injects it so this policy never imports
    the application-layer attempt repository.

    Each row is recovered inside its own ``db.begin_nested()``
    SAVEPOINT — the heartbeat owns the single sweep-wide commit, so a
    lost CAS or a dispatcher error on one row rolls back only that
    row's work; the sweep continues and the counter reflects rows that
    actually applied.

    Returns the number of rows that flipped to a terminal status in
    this call (the heartbeat aggregator reports it as the
    ``leases_recovered`` counter).
    """
    running_tasks = db.query(TaskLog).filter(TaskLog.status == TaskStatus.RUNNING).all()
    if not running_tasks:
        return 0
    analysis_session_ids = {
        item.task_target_id
        for item in running_tasks
        if item.task_type == TaskType.SESSION_ANALYSIS and item.task_target_id is not None
    }
    analysis_aggregates = _load_analysis_aggregates(db, analysis_session_ids)
    last_progress_by_session = _load_last_progress(db)

    timeout_count = 0
    for item in running_tasks:
        try:
            with db.begin_nested():
                applied = _handle_running_item(
                    db,
                    item,
                    now=now,
                    analysis_aggregates=analysis_aggregates,
                    last_progress_by_session=last_progress_by_session,
                    dispatcher=dispatcher,
                    on_daily_summary_terminal=on_daily_summary_terminal,
                )
        except Exception:
            logger.exception(
                "Lease recovery failed for task_log_id=%s task_type=%s; sweep continues",
                item.id,
                item.task_type,
            )
            applied = False
        if applied:
            timeout_count += 1
    return timeout_count


__all__ = [
    "DailySummaryTerminalCallback",
    "DailySummaryTerminalOutcome",
    "recover_timed_out_tasks",
]

"""Analysis-lease recovery — re-queue or finalize a lease-expired analyzer.

The :func:`resume_lost_analysis` policy is the analysis-specific
half of the lease-expiry recovery decision. The
:mod:`src.services.maintenance.running_lease_recovery` loop picks
up a lease-expired ``SESSION_ANALYSIS`` row and delegates here to
either:

* re-queue a fresh analysis dispatch via the outbox
  (``ANALYSIS_RECOVERY_MAX_ATTEMPTS`` not yet exhausted), or
* finalize the row as ``TIMEOUT`` with the
  ``analysis_recovery_limit_reached`` reason (budget exhausted).

The split keeps the loop body in
:mod:`.running_lease_recovery` free of the
``VideoSession.analysis_status`` coupling and keeps the
``ANALYSIS_RECOVERY_MAX_ATTEMPTS`` budget logic local to this
module.

Transaction ownership
=====================

This policy never calls ``commit()`` / ``rollback()`` on ``db``: the
heartbeat orchestrator (:mod:`src.tasks._task_maintenance_orchestration`)
owns the single sweep-wide commit, and the caller
(:mod:`.running_lease_recovery` / :mod:`.unleased_recovery`) wraps each
row's recovery in its own ``db.begin_nested()`` SAVEPOINT. The
``TIMEOUT`` flip, the session rollback, the inline audits and the
dispatcher's fresh ``PENDING`` / ``TaskDelivery`` rows therefore
commit **atomically**: a dispatcher error rolls the whole row back
(via SAVEPOINT rollback) so the next sweep retries it, and a lost CAS
writes nothing and simply reports ``applied=False``.

The dispatcher ``dispatch_analyze_session`` call is still issued
(for test observability via ``FakeTaskDispatcher`` and for the
production ``CeleryTaskDispatcher`` to materialise the fresh
``PENDING`` run that the worker will actually pick up). The two rows
are deliberately distinct: the recovered ``TIMEOUT`` row records "this
lease expired", the dispatcher's row materialises the new
``PENDING`` run. The worker-side
``bind_or_create_running_task_log`` short-circuits stale messages
(the matched task_log is terminal) and binds the dispatcher's
row to the new ``PENDING`` candidate.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.pipeline_constants import (
    SessionAnalysisStatus,
    TaskStatus,
    TaskType,
)
from src.models.task_log import TaskLog
from src.models.video_session import VideoSession
from src.orchestration.pipeline.commands import AnalyzeSessionCommand
from src.orchestration.ports.task_dispatcher import TaskDispatcherPort
from src.services.pipeline_state import transition_session, transition_task_log

logger = logging.getLogger(__name__)


def resume_lost_analysis(
    db: Session,
    task_log: TaskLog,
    now: datetime,
    *,
    dispatcher: TaskDispatcherPort,
) -> bool:
    """Terminalise a lease-expired analysis worker and (budget permitting) re-queue it.

    Returns ``True`` when the recovery CAS applied — either the fresh
    dispatch was issued or the recovery budget was exhausted (the row
    is flipped to TIMEOUT in that case). Returns ``False`` when the
    CAS lost the race against a concurrent beat (nothing was written).
    The caller runs this inside a SAVEPOINT, so an exception from the
    dispatcher rolls this row's work back without touching the rest
    of the sweep.

    Mirrors the previous behaviour exactly — the existing
    ``tests/unit/test_task_maintenance.py::test_worker_loss_after_checkpoint_auto_resumes_exactly_once``
    and ``tests/integration/test_task_maintenance_postgres.py`` PG
    concurrency case are the load-bearing specs.
    """
    if task_log.task_type != TaskType.SESSION_ANALYSIS:
        return False
    if (
        task_log.task_target_id is None
        or task_log.cancel_requested
        or task_log.status not in ("running", "pending")
    ):
        return False
    pre_timeout_status = TaskStatus(str(task_log.status))
    next_attempt = task_log.recovery_attempt + 1
    session = db.query(VideoSession).filter(VideoSession.id == task_log.task_target_id).first()
    if next_attempt > settings.ANALYSIS_RECOVERY_MAX_ATTEMPTS:
        claimed = transition_task_log(
            db,
            task_log.id,
            pre_timeout_status,
            TaskStatus.TIMEOUT,
            reason="analysis_recovery_limit_reached",
            source="resume_lost_analysis",
        )
        if not claimed.applied:
            return False
        task_log.finished_at = now
        task_log.message = f"Automatic recovery limit reached for session {task_log.task_target_id}"
        task_log.recovery_attempt = next_attempt
        if session is not None and session.analysis_status == SessionAnalysisStatus.ANALYZING:
            transition_session(
                db,
                session.id,
                SessionAnalysisStatus.ANALYZING,
                SessionAnalysisStatus.SEALED,
                reason="analysis_recovery_limit_reached",
                source="resume_lost_analysis",
                task_log=task_log,
            )
        return True

    claimed = transition_task_log(
        db,
        task_log.id,
        pre_timeout_status,
        TaskStatus.TIMEOUT,
        reason="analysis_lease_expired",
        source="resume_lost_analysis",
    )
    if not claimed.applied:
        return False
    task_log.finished_at = now
    task_log.message = f"Analysis worker lease expired; automatic recovery {next_attempt} scheduled"
    task_log.recovery_attempt = next_attempt
    if session is not None and session.analysis_status == SessionAnalysisStatus.ANALYZING:
        transition_session(
            db,
            session.id,
            SessionAnalysisStatus.ANALYZING,
            SessionAnalysisStatus.SEALED,
            reason="analysis_lease_expired",
            source="resume_lost_analysis",
            task_log=task_log,
        )
    priority = "hot"
    if isinstance(task_log.detail_json, dict):
        priority = str(task_log.detail_json.get("priority") or priority)
    dispatcher.dispatch_analyze_session(
        db,
        AnalyzeSessionCommand(
            session_id=task_log.task_target_id,
            priority=priority,
            recovery_attempt=next_attempt,
        ),
    )
    return True


__all__ = ["resume_lost_analysis"]

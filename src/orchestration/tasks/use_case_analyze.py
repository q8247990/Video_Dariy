"""Manual session-analysis trigger use case for ``POST /tasks/analyze/{session_id}``.

The endpoint used to interleave three concerns: state guards, a
``FAILED`` / ``PARTIAL`` / ``SUCCESS`` → ``SEALED`` walk-back through the
central session state machine, and the dispatch/delivery flow. All three live
here now; the endpoint only injects its ``transition_session`` symbol so the
HTTP-level race test can keep patching that seam
(``tests/integration/test_tasks_http.py::test_analyze_returns_conflict_when_state_changes_mid_request``).

Committed sub-states match the legacy endpoint byte for byte: the walk-back is
committed on its own **before** the dispatch transaction, a lost CAS rolls the
session back and answers ``4004`` (``session.state_changed``) without
dispatching.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session

from src.contracts.commands import AnalyzeSessionCommand
from src.core.i18n import t
from src.domain.enums import SessionAnalysisStatus, TaskType
from src.models.video_session import VideoSession
from src.orchestration.tasks.use_case_dispatch import (
    TaskDispatchResult,
    run_dispatch_with_delivery,
)
from src.ports.task_dispatcher import TaskDispatcherPort
from src.services.pipeline_state import TransitionResult, transition_session

#: Signature of the :func:`src.services.pipeline_state.transition_session` seam.
TransitionFn = Callable[..., TransitionResult]


def trigger_analyze_use_case(
    db: Session,
    *,
    session_id: int,
    locale: str,
    orchestrator: TaskDispatcherPort,
    transition_session: TransitionFn = transition_session,
) -> TaskDispatchResult:
    """Dispatch AI analysis for a sealed (or walk-back-able) session.

    Legacy behaviour preserved verbatim:

    * unknown session → ``4002`` (``session.not_found``);
    * ``ANALYZING`` → ``4004`` (``session.is_analyzing``);
    * ``OPEN`` → ``4004`` (``session.is_open``);
    * ``FAILED`` / ``PARTIAL`` / ``SUCCESS`` → CAS walk-back to ``SEALED``
      (committed before dispatch); a lost race → ``db.rollback()`` + ``4004``
      (``session.state_changed``), nothing dispatched;
    * ``priority`` falls back to the stored ``analysis_priority`` then ``"hot"``;
    * broker unavailable → ``5001`` (``task.queue_unavailable``).
    """

    session = db.query(VideoSession).filter(VideoSession.id == session_id).first()
    if session is None:
        return TaskDispatchResult(error_code=4002, error_message=t("session.not_found", locale))
    if session.analysis_status == SessionAnalysisStatus.ANALYZING:
        return TaskDispatchResult(error_code=4004, error_message=t("session.is_analyzing", locale))
    if session.analysis_status == SessionAnalysisStatus.OPEN:
        return TaskDispatchResult(error_code=4004, error_message=t("session.is_open", locale))

    if session.analysis_status in (
        SessionAnalysisStatus.FAILED,
        SessionAnalysisStatus.PARTIAL,
        SessionAnalysisStatus.SUCCESS,
    ):
        transitioned = transition_session(
            db,
            session.id,
            SessionAnalysisStatus(session.analysis_status),
            SessionAnalysisStatus.SEALED,
            reason="manual_reanalysis",
            source="api",
        )
        if not transitioned.applied:
            db.rollback()
            return TaskDispatchResult(
                error_code=4004, error_message=t("session.state_changed", locale)
            )
        db.commit()

    priority = session.analysis_priority or "hot"

    def _dispatch() -> str | None:
        return orchestrator.dispatch_analyze_session(
            db,
            AnalyzeSessionCommand(session_id=session_id, priority=priority),
        )

    return run_dispatch_with_delivery(
        db,
        locale=locale,
        task_type=TaskType.SESSION_ANALYSIS,
        target=session_id,
        dispatch=_dispatch,
    )


__all__ = ["TransitionFn", "trigger_analyze_use_case", "transition_session"]
